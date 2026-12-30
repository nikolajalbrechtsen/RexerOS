"""App store. Every app runs in a Debian container of its own, with Docker inside.

A ready-made Debian system with Docker (the base) is prepared in the background and copied for each
app. What the server knows about an app is kept beside its container, in app.json, so snapshots,
backups and moves to another server take the whole app along.
"""
import asyncio
import io
import json
import os
import re
import secrets
import shlex
import shutil
import tarfile
import tempfile
import time

from . import demo
from .containers import LXC, build_config, make_from_image, new_mac
from .oldapps import PULL, OldApps
from .util import ApiError, DATA_DIR, check_int, clean_text, pipe, run, save_json

BASE = f"{DATA_DIR}/cache/app-base.tar.zst"
BASE_NAME = "app-base"
BASE_AGE = 30 * 86400
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
ATTACH = ("--clear-env", "-v", "HOME=/root", "-v", "LC_ALL=C.UTF-8", "-v", "DEBIAN_FRONTEND=noninteractive",
          "-v", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "--", "/bin/sh", "-c")

# Runs once, inside the base.
PREPARE = r"""set -e
for i in $(seq 60); do getent hosts deb.debian.org >/dev/null && break; sleep 1; done
apt-get update -q
apt-get -y -q upgrade
apt-get install -y -q --no-install-recommends docker.io docker-cli docker-compose openssl ca-certificates
mkdir -p /opt/apps /etc/docker /etc/systemd/resolved.conf.d
echo '{"log-driver": "local"}' >/etc/docker/daemon.json
# Frees port 53 for apps such as Pi-hole.
printf '[Resolve]\nDNSStubListener=no\n' >/etc/systemd/resolved.conf.d/rexeros.conf
if [ -d /run/systemd/resolve ]; then ln -sf /run/systemd/resolve/resolv.conf /etc/resolv.conf; fi
# Starts the app with its container, whatever its compose file says about restarts.
cat >/etc/systemd/system/rexeros-app.service <<'UNIT'
[Unit]
Description=The app in this container
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service
ConditionPathExistsGlob=/opt/apps/*/.ready
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'cd "$(dirname /opt/apps/*/.ready)" && docker-compose up -d'
[Install]
WantedBy=multi-user.target
UNIT
systemctl enable rexeros-app.service
systemctl mask sys-kernel-config.mount sys-kernel-debug.mount
docker info >/dev/null
apt-get clean
rm -rf /var/lib/apt/lists/*
"""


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


def demo_files():
    """The demo site and its web server's settings, as an archive to unpack beside the compose file."""
    data = io.BytesIO()

    def plain(item):
        item.uid = item.gid = 0
        item.uname = item.gname = "root"
        item.mode = 0o755 if item.isdir() else 0o644
        return item

    with tempfile.TemporaryDirectory() as work, tarfile.open(fileobj=data, mode="w") as out:
        demo.build(f"{work}/site")
        os.mkdir(f"{work}/nginx")
        shutil.copyfile(demo.PARTS / "nginx.conf", f"{work}/nginx/default.conf")
        for name in ("site", "nginx"):
            out.add(f"{work}/{name}", name, filter=plain)
    return data.getvalue()


def env_text(env):
    return "".join(f"{key}={value}\n" for key, value in env.items())


def app_state(guest, found):
    """One word for an app: from its container, and the states of the Docker containers in it."""
    if guest["status"] != "running":
        return "stopped"
    if found is None:
        return "unknown"
    good = [s in ("running", "exited 0") for s in found]
    return "running" if found and all(good) else "partial" if any(good) else "stopped"


class Apps:
    def __init__(self, containers, vms, catalog):
        self.containers = containers
        self.old = OldApps(vms)
        self.catalog = load_catalog(catalog)
        self._base = asyncio.Lock()
        self._again, self._tries = 0, 0
        self._states = {}

    # --- the base -------------------------------------------------------
    @staticmethod
    def base_ready():
        return os.path.exists(BASE)

    def base_due(self, now=None):
        """Is it time to prepare the base in the background? After a failure, wait longer each time."""
        now = now or time.time()
        if self._base.locked() or now < self._again:
            return False
        return not os.path.exists(BASE) or now - os.path.getmtime(BASE) > BASE_AGE

    async def prepare_base(self, task):
        async with self._base:
            self._again = time.time() + min(6 * 3600, 300 * 4 ** self._tries)
            self._tries += 1
            await self._make_base(task)
            self._tries = 0

    async def _ensure_base(self, task):
        if self._base.locked():
            task.say("Waiting until the app store has prepared its Debian system")
        async with self._base:
            if os.path.exists(BASE):
                code, _ = await run("zstd", "-tq", BASE, check=False, timeout=600)
                if code == 0:
                    return
                task.say("The prepared Debian system is damaged, so a new one is made")
                os.unlink(BASE)
            await self._make_base(task)

    async def _make_base(self, task):
        """Debian with Docker, packed into one file."""
        folder, unit, conf = f"{LXC}/{BASE_NAME}", f"lxc@{BASE_NAME}.service", "/run/rexeros/app-base.conf"
        os.makedirs(os.path.dirname(BASE), exist_ok=True)
        await self._drop_base(folder, unit)
        with open(conf, "w", encoding="utf-8") as handle:
            handle.write(build_config("base", BASE_NAME, os.cpu_count() or 1, 2048, new_mac()))
        try:
            task.say("Downloading Debian")
            await make_from_image(BASE_NAME, conf, "debian", "trixie")
            os.chmod(folder, 0o711)
            await run("systemctl", "start", unit)
            await self._started(BASE_NAME)
            task.say("Installing Docker in it")
            await self.inside(BASE_NAME, PREPARE, timeout=1800)
            await run("systemctl", "stop", unit, timeout=120)
            # Every copy must get an identity of its own, or they would all be given the same address.
            for name in ("etc/machine-id", "var/lib/dbus/machine-id"):
                path = f"{folder}/rootfs/{name}"
                if os.path.isfile(path) and not os.path.islink(path):
                    os.truncate(path, 0)
            task.say("Packing")
            await self.containers.pack(folder, BASE)
            task.say("The app store is ready")
        finally:
            if os.path.exists(conf):
                os.unlink(conf)
            await self._drop_base(folder, unit)

    @staticmethod
    async def _drop_base(folder, unit):
        if os.path.isdir(folder):
            await run("systemctl", "stop", unit, check=False, timeout=120)
            await run("lxc-destroy", "-f", "-n", BASE_NAME, check=False, timeout=300)
            await asyncio.to_thread(shutil.rmtree, folder, True)
        await run("systemctl", "reset-failed", unit, check=False)

    # --- what is installed ----------------------------------------------
    @staticmethod
    async def inside(ctid, command, stdin=None, timeout=60):
        _, out = await run("lxc-attach", "-n", str(ctid), *ATTACH, command, stdin=stdin, timeout=timeout)
        return out

    def meta(self, number):
        if not str(number).isdigit():
            raise ApiError("That app is not installed.", 404)
        try:
            with open(f"{LXC}/{int(number)}/app.json", encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            raise ApiError("That app is not installed.", 404) from None

    async def _look(self, guest, limit):
        """States of the Docker containers of one app, asked at most every five seconds."""
        if guest["status"] != "running":
            self._states.pop(guest["id"], None)
            return None
        known = self._states.get(guest["id"])
        if known and time.monotonic() - known[0] < 5:
            return known[1]
        async with limit:
            try:
                out = await self.inside(guest["id"], "docker ps -a --format '{{.State}}|{{.Status}}'", timeout=20)
                found = []
                for line in out.splitlines():
                    state, bar, text = line.partition("|")
                    if bar:  # a helper that did its work and ended well is fine
                        found.append("exited 0" if text.startswith("Exited (0)") else state)
            except ApiError:
                found = None
        self._states[guest["id"]] = (time.monotonic(), found)
        return found

    async def overview(self, guests, secrets_too=True):
        mine = [g for g in guests if g.get("app")]
        limit = asyncio.Semaphore(4)
        states = await asyncio.gather(*(self._look(g, limit) for g in mine))
        result = []
        for guest, found in zip(mine, states):
            try:
                meta = self.meta(guest["id"])
            except ApiError:
                continue  # deleted just now
            url = (f"{meta.get('scheme', 'http')}://{guest['ip']}:{meta['port']}{meta.get('path', '')}"
                   if guest["ip"] and meta.get("port") else None)
            result.append({**meta, "id": str(guest["id"]), "guest": guest["name"], "url": url,
                           "state": app_state(guest, found), "env": meta["env"] if secrets_too else {}})
        vm = await self.old.vm() if self.old.installed() else None
        return {"ready": self.base_ready(), "installed": result + await self.old.list(secrets_too),
                "vm": vm and {"id": vm["id"], "status": vm["status"]},
                "catalog": [{k: a.get(k) for k in ("id", "name", "description", "category", "icon", "settings", "note",
                                                   "memory")} for a in self.catalog.values()]}

    # --- installing -----------------------------------------------------
    def prepare(self, app_id, body):
        app = self.catalog.get(app_id)
        if not app:
            raise ApiError("That app is not in the store.", 404)
        return app, make_env(app, body)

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

    @staticmethod
    def describe(app, env):
        port = env.get(app.get("port_setting", ""))
        return {"app": app["id"], "name": app["name"], "icon": app.get("icon", "box"), "custom": bool(app.get("custom")),
                "port": int(port) if port else None, "scheme": app.get("scheme", "http"), "path": app.get("path", ""),
                "note": app.get("note"), "env": env}

    async def deploy(self, task, number, app, env):
        await self._container(task, number, app["id"], self.describe(app, env), app.get("memory"))
        await self._install(task, number, app, env)

    async def _container(self, task, number, name, meta, memory=None):
        """A new, running copy of the base."""
        await self._ensure_base(task)
        if shutil.disk_usage(LXC).free < 4 << 30:
            raise ApiError("At least 4 GB of free space is needed on the system disk.", 507)
        task.say("Making a Debian container for it")
        await self.containers.import_(BASE, number, True, name=name)
        save_json(f"{LXC}/{int(number)}/app.json", meta)
        # A limit, not a reservation: memory that an app does not use stays free for others.
        await self.containers.update(number, {"cores": min(4, os.cpu_count() or 1), "memory": max(2048, memory or 0),
                                              "autostart": True})
        await self.containers.action(number, "start")
        await self._online(number)

    @staticmethod
    async def _started(name):
        """systemd is content as soon as LXC has begun; commands inside work a moment later."""
        await run("lxc-wait", "-n", str(name), "-s", "RUNNING", "-t", "60", timeout=70)

    async def _online(self, number):
        await self._started(number)
        await self.inside(number, "for i in $(seq 90); do docker info >/dev/null 2>&1 && ip -4 route get 1.1.1.1 "
                                  ">/dev/null 2>&1 && exit 0; sleep 1; done; echo 'The container got no network address. "
                                  "Check that your network gives out addresses (DHCP).'; exit 1", timeout=120)

    async def _install(self, task, number, app, env):
        folder = shlex.quote(f"/opt/apps/{app['id']}")
        await self.inside(number, f"mkdir -p {folder} && chmod 700 {folder}")
        await self.inside(number, f"cat > {folder}/compose.yaml", stdin=app["compose"])
        await self.inside(number, f"umask 077; cat > {folder}/.env", stdin=env_text(env))
        if app.get("built"):
            await self._send_demo(number)
        if app.get("tls"):  # some apps only work over HTTPS, so give them a certificate of their own
            await self.inside(number, f"cd {folder} && mkdir -p tls && [ -s tls/key.pem ] || openssl req -x509 -newkey "
                                      f"rsa:2048 -nodes -days 3650 -subj /CN={app['id']} -keyout {folder}/tls/key.pem "
                                      f"-out {folder}/tls/cert.pem 2>/dev/null")
        task.say(f"Downloading and starting {app['name']}")
        await self.inside(number, f"cd {folder} && touch .ready && {{ {PULL}; }} && "
                                  "docker-compose --progress plain up -d --remove-orphans", timeout=3600)
        self._states.pop(number, None)
        task.say(f"{app['name']} is running")

    async def _send_demo(self, number):
        files = await asyncio.to_thread(demo_files)
        # The folders stay the same ones, because the running web server holds on to them.
        await self.inside(number, "cd /opt/apps/rexeros-demo && mkdir -p site nginx && find site nginx -mindepth 1 -delete && tar -xf -",
                          stdin=files)

    # --- looking after an installed app -----------------------------------
    async def action(self, task, number, action):
        meta = self.meta(number)
        number = int(number)
        guest = next(g for g in await self.containers.list() if g["id"] == number)
        if action not in ("start", "stop", "restart", "update"):
            raise ApiError("Unknown action.")
        if action == "stop":
            await self.containers.action(number, "shutdown")
            return
        if action == "restart" and guest["status"] == "running":
            await self.containers.action(number, "reboot")
        elif guest["status"] != "running":
            await self.containers.action(number, "start")
        await self._online(number)
        go = 'cd "$(dirname /opt/apps/*/compose.yaml)" && '
        if action == "update":
            task.say("Updating Debian in the container")
            await self.inside(number, "apt-get update -q && apt-get -y -q -o Dpkg::Options::=--force-confold upgrade && "
                                      "apt-get clean", timeout=1800)
            await self._online(number)
            task.say("Updating the app")
            if self.catalog.get(meta["app"], {}).get("built") and not meta.get("custom"):
                await self._send_demo(number)
                go += "docker-compose restart && "
            out = await self.inside(number, f"systemctl start rexeros-app.service; {go} {{ {PULL}; }} && docker-compose up -d --remove-orphans && "
                                            "docker image prune -f", timeout=3600)
        else:
            # The container starts the app by itself; this waits until it has.
            out = await self.inside(number, f"{go} touch .ready && systemctl start rexeros-app.service", timeout=600)
        self._states.pop(number, None)
        task.say(clean_text(out).strip()[-800:])

    async def remove(self, number):
        self.meta(number)
        guest = next((g for g in await self.containers.list() if g["id"] == int(number)), None)
        if guest and guest["status"] != "stopped":
            await self.containers.action(int(number), "stop")
        await self.containers.delete(int(number))

    async def logs(self, number):
        self.meta(number)
        return clean_text(await self.inside(
            number, 'cd "$(dirname /opt/apps/*/compose.yaml)" && docker-compose logs --no-color --tail 200'))

    # --- from the old apps VM into a container ------------------------------
    async def move_old(self, task, number, name):
        old = self.old.get(name)
        meta = {**{k: old.get(k) for k in ("name", "icon", "custom", "port", "scheme", "path", "note", "env")}, "app": name}
        if name in self.catalog:
            meta["note"] = self.catalog[name].get("note")
        await self._container(task, number, name, meta, self.catalog.get(name, {}).get("memory"))
        folder = shlex.quote(f"/opt/apps/{name}")
        task.say("Stopping the app in the old VM")
        await self.old.ssh(f"cd {folder} && docker-compose stop", timeout=300)
        try:
            volumes = await self.old.volumes(name)
            for volume in volumes:  # labelled as Compose does it, so that it finds them again
                await self.inside(number, f"docker volume create --label com.docker.compose.project={shlex.quote(name)} --label "
                                          f"com.docker.compose.volume={shlex.quote(volume[len(name) + 1:])} {shlex.quote(volume)}")
            paths = " ".join(shlex.quote(p) for p in (f"opt/apps/{name}", *(f"var/lib/docker/volumes/{v}/_data" for v in volumes)))
            task.say("Copying its data")
            await pipe(await self.old.command(f"tar -C / --numeric-owner --xattrs --acls -S -cf - {paths}"),
                       ["lxc-attach", "-n", str(number), *ATTACH, "tar -C / --numeric-owner --xattrs --acls -xpf -"])
            task.say("Starting it in its own container")
            await self.inside(number, f"cd {folder} && touch .ready && {{ {PULL}; }} && docker-compose up -d --remove-orphans",
                              timeout=3600)
        except BaseException:
            await self.old.ssh(f"cd {folder} && docker-compose up -d", timeout=300)
            raise
        await self.old.remove(name, wipe=False)
        task.say(f"{old['name']} now has its own container. A copy of its old data stays in the docker-apps VM until you delete that VM.")
