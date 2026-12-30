"""App store. Docker apps run inside one dedicated VM, away from the host.

The host keeps the source of truth (compose file, settings and generated secrets)
and drives Docker in the VM over SSH with a key made for that purpose.
"""
import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil

import aiohttp

from .util import ApiError, CONF_DIR, DATA_DIR, check_int, run
from .vms import IMAGES

VMID = 900
ROOT = f"{DATA_DIR}/apps"
CACHE = f"{DATA_DIR}/cache"
KEYS = f"{CONF_DIR}/apps-vm"
CLOUD = "https://cloud.debian.org/images/cloud/trixie/latest"
CLOUD_IMAGE = "debian-13-genericcloud-amd64.qcow2"
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


def load_catalog(folder):
    apps = {}
    for name in sorted(os.listdir(folder)):
        meta = os.path.join(folder, name, "app.json")
        if ID_RE.fullmatch(name) and os.path.isfile(meta):
            with open(meta, encoding="utf-8") as handle:
                app = json.load(handle)
            with open(os.path.join(folder, name, "compose.yaml"), encoding="utf-8") as handle:
                app["compose"] = handle.read()
            app["id"] = name
            apps[name] = app
    return apps


def make_env(app, body, old=None):
    """Values for the app's .env file. Secrets are generated once and then kept."""
    old = old or {}
    env = {}
    given = body.get("settings") or {}
    for item in app.get("settings", []):
        key, kind = item["key"], item["type"]
        if kind == "secret":
            env[key] = old.get(key) or secrets.token_hex(16)
        elif kind == "port":
            env[key] = str(check_int(given, key, 1, 65535, int(old.get(key, item["default"]))))
        else:
            value = str(given.get(key, old.get(key, item.get("default", ""))))
            if not re.fullmatch(r"[A-Za-z0-9 _./:@+-]{0,200}", value):
                raise ApiError(f"{item['label']} contains characters that are not allowed.")
            env[key] = value
    return env


def env_text(env):
    return "".join(f"{key}={value}\n" for key, value in env.items())


def cloud_config(public_key, host_private, host_public):
    """cloud-init user data. JSON is valid YAML, which avoids quoting mistakes."""
    return "#cloud-config\n" + json.dumps({
        "hostname": "docker-apps", "disable_root": False, "ssh_pwauth": False,
        "ssh_deletekeys": True,
        "ssh_keys": {"ed25519_private": host_private, "ed25519_public": host_public},
        "users": [{"name": "root", "lock_passwd": True, "ssh_authorized_keys": [public_key]}],
        "write_files": [
            # Frees port 53 for apps such as Pi-hole.
            {"path": "/etc/systemd/resolved.conf.d/rexeros.conf",
             "content": "[Resolve]\nDNSStubListener=no\n"},
            {"path": "/etc/docker/daemon.json",
             "content": json.dumps({"log-driver": "local"})},
        ],
        "package_update": True,
        "packages": ["qemu-guest-agent", "docker.io", "docker-cli", "docker-compose", "openssl"],
        "runcmd": [
            "ln -sf /run/systemd/resolve/resolv.conf /etc/resolv.conf",
            "systemctl restart systemd-resolved || true",
            "systemctl enable --now qemu-guest-agent || true",
            "systemctl enable --now docker",
            "mkdir -p /opt/apps",
        ],
    }, indent=1)


# Registries sometimes refuse a download for a moment, so try three times.
PULL = ("for try in 1 2 3; do docker-compose --progress quiet pull && break; "
        "[ $try = 3 ] && exit 1; sleep 10; done")


class Apps:
    def __init__(self, vms, catalog):
        self.vms = vms
        self.catalog = load_catalog(catalog)
        self.lock = asyncio.Lock()
        self.busy = False
        self._ready = False

    # --- the VM ---------------------------------------------------------
    async def vm(self):
        return next((v for v in await self.vms.list() if v["id"] == VMID), None)

    @staticmethod
    def parse_setup(body):
        return {"cores": check_int(body, "cores", 1, 128, 2),
                "memory": check_int(body, "memory", 1024, 1048576, 2048),
                "disk": check_int(body, "disk", 10, 65536, 40)}

    async def setup(self, task, spec):
        async with self.lock:
            self.busy = True
            try:
                if await self.vm():
                    raise ApiError("The apps VM already exists.")
                base = await self._cloud_image(task)
                os.makedirs(KEYS, mode=0o700, exist_ok=True)
                for name in ("client", "host"):
                    if not os.path.exists(f"{KEYS}/{name}"):
                        await run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"rexeros-{name}",
                                  "-f", f"{KEYS}/{name}")
                texts = {}
                for name in ("client.pub", "host", "host.pub"):
                    with open(f"{KEYS}/{name}", encoding="ascii") as handle:
                        texts[name] = handle.read()
                with open(f"{KEYS}/known_hosts", "w", encoding="ascii") as handle:
                    handle.write("docker-apps " + texts["host.pub"])

                task.say("Preparing the disk")
                disk, seed = f"{IMAGES}/{VMID}.qcow2", f"{IMAGES}/{VMID}-seed.iso"
                work = f"/run/rexeros/seed-{VMID}"
                os.makedirs(work, mode=0o700, exist_ok=True)
                try:
                    with open(f"{work}/user-data", "w", encoding="utf-8") as handle:
                        handle.write(cloud_config(texts["client.pub"].strip(), texts["host"],
                                                  texts["host.pub"].strip()))
                    with open(f"{work}/meta-data", "w", encoding="utf-8") as handle:
                        handle.write(f"instance-id: rexeros-{secrets.token_hex(4)}\n")
                    await run("genisoimage", "-quiet", "-V", "cidata", "-J", "-r", "-o", seed,
                              f"{work}/user-data", f"{work}/meta-data")
                    os.chmod(seed, 0o600)  # holds the VM's SSH host key
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                await run("qemu-img", "convert", "-O", "qcow2", base, disk, timeout=900)
                await run("qemu-img", "resize", "-q", disk, f"{spec['disk']}G")
                await self.vms.create(VMID, {
                    "storage": "local", "name": "docker-apps", "os": "linux", "role": "apps", "firmware": "bios",
                    "seed_path": seed, "autostart": True, "start": True, **spec}, disk_ready=True)
                task.say("Starting the VM and installing Docker. This takes a few minutes.")
                await self._wait_ready(task)
                task.say("The app store is ready")
            finally:
                self.busy = False

    async def _cloud_image(self, task):
        os.makedirs(CACHE, exist_ok=True)
        path = f"{CACHE}/{CLOUD_IMAGE}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3600, sock_read=60)) as http:
                async with http.get(f"{CLOUD}/SHA512SUMS") as reply:
                    reply.raise_for_status()
                    sums = dict(reversed(line.split()) for line in (await reply.text()).splitlines() if line)
                want = sums[CLOUD_IMAGE]
                if os.path.exists(path) and await asyncio.to_thread(self._sha512, path) == want:
                    return path
                task.say("Downloading the Debian cloud image")
                digest = hashlib.sha512()
                async with http.get(f"{CLOUD}/{CLOUD_IMAGE}") as reply:
                    reply.raise_for_status()
                    size, done = reply.content_length or 0, 0
                    with open(path + ".part", "wb") as handle:
                        async for chunk in reply.content.iter_chunked(1 << 20):
                            handle.write(chunk)
                            digest.update(chunk)
                            done += len(chunk)
                            task.progress = round(100 * done / size) if size else None
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError) as err:
            raise ApiError(f"Could not download the Debian image: {err!r}", 502) from None
        task.progress = None
        if digest.hexdigest() != want:
            os.unlink(path + ".part")
            raise ApiError("The downloaded Debian image failed its checksum, so it was discarded.", 502)
        os.replace(path + ".part", path)
        return path

    @staticmethod
    def _sha512(path):
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha512").hexdigest()

    async def _wait_ready(self, task):
        for _ in range(180):
            try:
                await self.ssh("true", timeout=15)
                break
            except ApiError:
                await asyncio.sleep(5)
        else:
            raise ApiError("The apps VM did not come online. Check that the network gives out "
                           "addresses by DHCP. To try again, delete the docker-apps VM and set up "
                           "the app store once more.", 504)
        task.say("The VM is online, installing Docker")
        await self.ssh("cloud-init status --wait >/dev/null; docker version >/dev/null && "
                       "docker-compose version", timeout=1800)
        self._ready = True

    async def ssh(self, command, stdin=None, timeout=60):
        vm = await self.vm()
        if not vm or vm["status"] != "running":
            raise ApiError("The apps VM is not running.", 409)
        if not vm["ip"]:
            raise ApiError("The apps VM has no network address yet.", 409)
        _, out = await run(
            "ssh", "-i", f"{KEYS}/client", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", f"UserKnownHostsFile={KEYS}/known_hosts", "-o", "StrictHostKeyChecking=yes",
            "-o", "HostKeyAlias=docker-apps", "-o", "ControlMaster=auto", "-o", "ControlPersist=60",
            "-o", "ControlPath=/run/rexeros/ssh-%C", "-o", "LogLevel=ERROR",
            f"root@{vm['ip']}", command, stdin=stdin, timeout=timeout)
        return out

    # --- apps -----------------------------------------------------------
    def installed(self):
        found = {}
        for name in sorted(os.listdir(ROOT)) if os.path.isdir(ROOT) else []:
            path = f"{ROOT}/{name}/meta.json"
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as handle:
                    found[name] = json.load(handle)
        return found

    async def overview(self, secrets_too=True):
        vm, installed = await self.vm(), self.installed()
        states = {}
        error = None
        if vm and vm["status"] == "running" and not self.busy:
            try:
                out = await self.ssh("docker ps -a --format '{{json .}}'", timeout=20)
                self._ready = True
                for line in out.splitlines():
                    if line.startswith("{"):
                        item = json.loads(line)
                        labels = dict(p.split("=", 1) for p in item["Labels"].split(",") if "=" in p)
                        states.setdefault(labels.get("com.docker.compose.project"), []).append(item["State"])
            except ApiError as err:
                error = err.message
        result = []
        for name, meta in installed.items():
            found = states.get(name, [])
            state = ("unknown" if error or not vm or vm["status"] != "running" else
                     "running" if found and all(s == "running" for s in found) else
                     "partial" if "running" in found else "stopped")
            url = None
            if vm and vm["ip"] and meta.get("port"):
                url = f"{meta.get('scheme', 'http')}://{vm['ip']}:{meta['port']}{meta.get('path', '')}"
            result.append({**meta, "id": name, "state": state, "url": url,
                           "env": meta["env"] if secrets_too else {}})
        return {
            "vm": vm, "busy": self.busy, "error": error, "installed": result,
            "catalog": [{k: a.get(k) for k in ("id", "name", "description", "category", "icon",
                                               "settings", "note", "memory")}
                        for a in self.catalog.values()],
        }

    async def deploy(self, task, app, env):
        async with self.lock:
            await self._deploy(task, app, env)

    async def _deploy(self, task, app, env):
        name = app["id"]
        for other, meta in self.installed().items():
            if other != name and set(meta.get("ports", [])) & self._ports(app, env):
                raise ApiError(f"{meta['name']} already uses that port. Choose another one.")
        quoted = shlex.quote(f"/opt/apps/{name}")
        await self.ssh(f"mkdir -p {quoted} && chmod 700 {quoted}")
        await self.ssh(f"cat > {quoted}/compose.yaml", stdin=app["compose"])
        await self.ssh(f"umask 077; cat > {quoted}/.env", stdin=env_text(env))
        if app.get("tls"):
            # Some apps only work over HTTPS, so give them a certificate of their own.
            await self.ssh(f"cd {quoted} && mkdir -p tls && [ -s tls/key.pem ] || openssl req -x509 -newkey "
                           "rsa:2048 -nodes -days 3650 -subj /CN=docker-apps -keyout "
                           f"{quoted}/tls/key.pem -out {quoted}/tls/cert.pem 2>/dev/null")
        # Saved before starting, so a failed start can still be seen and removed.
        folder = f"{ROOT}/{name}"
        os.makedirs(folder, mode=0o700, exist_ok=True)
        port = env.get(app.get("port_setting", ""))
        meta = {"name": app["name"], "icon": app.get("icon", "box"), "custom": bool(app.get("custom")),
                "port": int(port) if port else None, "scheme": app.get("scheme", "http"),
                "path": app.get("path", ""), "note": app.get("note"), "env": env,
                "ports": sorted(self._ports(app, env))}
        with open(f"{folder}/compose.yaml", "w", encoding="utf-8") as handle:
            handle.write(app["compose"])
        with open(f"{folder}/meta.json", "w", encoding="utf-8") as handle:
            json.dump(meta, handle, indent=1)
        task.say(f"Downloading and starting {app['name']}")
        out = await self.ssh(f"cd {quoted} && {{ {PULL}; }} && "
                             "docker-compose --progress plain up -d --remove-orphans", timeout=3600)
        task.say(out.strip()[-800:])
        task.say(f"{app['name']} is running")

    @staticmethod
    def _ports(app, env):
        return {int(env[s["key"]]) for s in app.get("settings", []) if s["type"] == "port"}

    def prepare(self, app_id, body):
        app = self.catalog.get(app_id)
        if not app:
            raise ApiError("That app is not in the store.", 404)
        old = self.installed().get(app_id, {}).get("env")
        return app, make_env(app, body, old)

    def prepare_custom(self, body):
        name, compose = str(body.get("name", "")), body.get("compose")
        if not ID_RE.fullmatch(name):
            raise ApiError("Use lowercase letters, numbers and dashes in the app name.")
        if name in self.catalog:
            raise ApiError("The store already has an app with that name. Choose another one.")
        if not isinstance(compose, str) or "services" not in compose or len(compose) > 200_000:
            raise ApiError("Paste a Docker Compose file with a services section.")
        port = check_int(body, "port", 1, 65535) if body.get("port") else None
        app = {"id": name, "name": name, "compose": compose, "custom": True, "port_setting": "WEB_PORT",
               "settings": [{"key": "WEB_PORT", "type": "port", "label": "Web port"}] if port else []}
        return app, {"WEB_PORT": str(port)} if port else {}

    async def action(self, task, name, action):
        if name not in self.installed():
            raise ApiError("That app is not installed.", 404)
        commands = {
            "start": "docker-compose up -d", "stop": "docker-compose stop",
            "restart": "docker-compose restart",
            "update": f"{{ {PULL}; }} && docker-compose up -d --remove-orphans && docker image prune -f",
        }
        if action not in commands:
            raise ApiError("Unknown action.")
        async with self.lock:
            out = await self.ssh(f"cd /opt/apps/{shlex.quote(name)} && {commands[action]}", timeout=3600)
        task.say(out.strip()[-800:])

    async def remove(self, task, name, delete_data):
        if name not in self.installed():
            raise ApiError("That app is not installed.", 404)
        quoted = f"/opt/apps/{shlex.quote(name)}"
        volumes = " -v" if delete_data else ""
        async with self.lock:
            await self.ssh(f"if [ -d {quoted} ]; then cd {quoted} && docker-compose down{volumes} "
                           f"--remove-orphans; fi", timeout=600)
            if delete_data:
                await self.ssh(f"rm -rf {quoted}", timeout=600)
            shutil.rmtree(f"{ROOT}/{name}")
        task.say("Removed, including its data" if delete_data else "Removed. Its data is still in the apps VM.")

    async def logs(self, name):
        if name not in self.installed():
            raise ApiError("That app is not installed.", 404)
        text = await self.ssh(
            f"cd /opt/apps/{shlex.quote(name)} && docker-compose logs --no-color --tail 200", timeout=60)
        return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
