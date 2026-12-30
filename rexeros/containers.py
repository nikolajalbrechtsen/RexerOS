"""Linux containers (LXC), unprivileged by default. The LXC name is the container ID."""
import asyncio
import json
import os
import re
import shutil
import secrets
import stat
import time

import aiohttp

from .util import ApiError, BRIDGE, DATA_DIR, check_int, check_name, run

LXC = "/var/lib/lxc"
SNAPSHOTS = f"{DATA_DIR}/ct-snapshots"
INDEX = "https://images.linuxcontainers.org/meta/1.0/index-system"
IMAGE_RE = re.compile(r"[a-z0-9]+")
RELEASE_RE = re.compile(r"[A-Za-z0-9._-]+")
DISTROS = ("debian", "ubuntu", "alpine", "fedora", "archlinux", "almalinux", "rockylinux",
           "opensuse", "devuan", "gentoo", "voidlinux", "centos", "kali")


def parse_index(text):
    """Turn the image server's index into {distro: [releases]} for amd64."""
    images = {}
    for line in text.splitlines():
        part = line.split(";")
        if len(part) >= 4 and part[2] == "amd64" and part[3] == "default" and part[0] in DISTROS:
            images.setdefault(part[0], set()).add(part[1])
    return {distro: sorted(images[distro], reverse=True) for distro in DISTROS if distro in images}


_download = asyncio.Lock()


async def make_from_image(name, conf, distro, release):
    """Make a container from a downloaded system image. One at a time: the tool replaces its shared copy of the
    image without looking whether somebody else is unpacking it."""
    async with _download:
        return await run("lxc-create", "-n", str(name), "-f", conf, "-t", "download", "--",
                         "-d", distro, "-r", release, "-a", "amd64", timeout=1800)


def build_config(ctid, name, cores, memory, mac):
    return "\n".join([
        f"lxc.uts.name = {name}",
        "lxc.net.0.type = veth",
        f"lxc.net.0.link = {BRIDGE}",
        "lxc.net.0.flags = up",
        f"lxc.net.0.veth.pair = ct{ctid}",  # a fixed name, which the firewall relies on
        f"lxc.net.0.hwaddr = {mac}",
        "lxc.idmap = u 0 100000 65536",
        "lxc.idmap = g 0 100000 65536",
        "lxc.apparmor.profile = generated",
        "lxc.apparmor.allow_nesting = 1",
        *limits(cores, memory),
    ]) + "\n"


def new_mac():
    return "02:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(5))


def limits(cores, memory):
    return [f"lxc.cgroup2.cpu.max = {cores * 100000} 100000",
            f"lxc.cgroup2.memory.max = {memory * 1048576}"]


def parse_config(text):
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            values[key.strip()] = value.strip()
    return values


def write_hostname(rootfs, name):
    write_inside(rootfs, "hostname", f"{name}\n")


def write_inside(rootfs, file, text):
    """Fill a file in the container's /etc. It controls these files, so never follow its links."""
    fds = []
    try:
        fds.append(os.open(rootfs, os.O_RDONLY | os.O_DIRECTORY))
        fds.append(os.open("etc", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[0]))
        fds.append(os.open(file, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[1]))
        if stat.S_ISREG(os.fstat(fds[2]).st_mode):
            os.truncate(fds[2], 0)
            os.write(fds[2], text.encode())
    except OSError:
        pass  # an unusual image; its name still applies through lxc.uts.name
    finally:
        for fd in fds:
            os.close(fd)


class Containers:
    def __init__(self):
        self._cpu = {}
        self._images = (0, {})

    def ids(self):
        try:
            return sorted(int(n) for n in os.listdir(LXC)
                          if n.isdigit() and os.path.isfile(f"{LXC}/{n}/config"))
        except FileNotFoundError:
            return []

    def _config_path(self, ctid):
        path = f"{LXC}/{int(ctid)}/config"
        if not os.path.isfile(path):
            raise ApiError(f"There is no container with ID {ctid}.", 404)
        return path

    async def images(self):
        stamp, images = self._images
        if not images or time.time() - stamp > 3600:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
                    async with http.get(INDEX) as reply:
                        reply.raise_for_status()
                        images = parse_index(await reply.text())
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise ApiError(f"Could not reach the container image server: {err}", 502) from None
            self._images = (time.time(), images)
        return images

    async def _describe(self, ctid):
        with open(self._config_path(ctid), encoding="utf-8") as handle:
            conf = parse_config(handle.read())
        cores = max(1, int(conf.get("lxc.cgroup2.cpu.max", "100000 100000").split()[0]) // 100000)
        info = {
            "id": ctid, "kind": "container", "name": conf.get("lxc.uts.name", str(ctid)),
            "status": "stopped", "cores": cores, "role": "user", "os": "linux",
            "app": self._app(ctid),
            "memory": int(conf.get("lxc.cgroup2.memory.max", 0)),
            "bridge": conf.get("lxc.net.0.link"), "mac": conf.get("lxc.net.0.hwaddr"),
            "autostart": os.path.exists(
                f"/etc/systemd/system/multi-user.target.wants/lxc@{ctid}.service"),
            "cpu": 0.0, "memory_used": 0, "ip": None,
        }
        _, text = await run("lxc-info", "-n", str(ctid), "-H", "-s", "-i", "-S", "-p", check=False)
        fields = {}
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                fields.setdefault(key.strip(), []).append(value.strip())
        if fields.get("State") == ["RUNNING"]:
            info["status"] = "running"
            info["iface"] = fields.get("Link", [None])[0]
            found = [a for a in fields.get("IP", []) if "." in a]
            if info["app"] or len(found) > 1:  # Docker inside has networks of its own
                found = await self._address(fields.get("PID", [""])[0])
            info["ip"] = found[0] if found else None
            info["memory_used"] = int(fields.get("Memory use", ["0"])[0] or 0)
            now, ns = time.monotonic(), int(fields.get("CPU use", ["0"])[0] or 0)
            last = self._cpu.get(ctid)
            if last and now > last[0] and ns >= last[1]:
                info["cpu"] = round(min(100.0, (ns - last[1]) / 1e7 / (now - last[0]) / cores), 1)
            self._cpu[ctid] = (now, ns)
        else:
            self._cpu.pop(ctid, None)
        return info

    @staticmethod
    def _app(ctid):
        """Which store app this container holds, if any."""
        try:
            with open(f"{LXC}/{int(ctid)}/app.json", encoding="utf-8") as handle:
                return json.load(handle).get("app")
        except (OSError, ValueError):
            return None

    @staticmethod
    async def _address(pid):
        if not pid.isdigit():
            return []
        code, out = await run("nsenter", "-t", pid, "-n", "ip", "-j", "-4", "addr", "show", "dev", "eth0", check=False)
        try:
            return [] if code else [a["local"] for link in json.loads(out) for a in link.get("addr_info", [])]
        except (ValueError, KeyError):
            return []

    async def list(self):
        found = await asyncio.gather(*(self._describe(i) for i in self.ids()), return_exceptions=True)
        return [item for item in found if isinstance(item, dict)]

    @staticmethod
    def parse_create(body):
        distro, release = str(body.get("distro", "")), str(body.get("release", ""))
        if not IMAGE_RE.fullmatch(distro) or not RELEASE_RE.fullmatch(release):
            raise ApiError("Choose a system image.")
        return {
            "name": check_name(body.get("name")), "distro": distro, "release": release,
            "cores": check_int(body, "cores", 1, 128, 1),
            "memory": check_int(body, "memory", 64, 4 * 1024 * 1024, 512),
            "autostart": bool(body.get("autostart", False)), "start": bool(body.get("start", True)),
        }

    async def create(self, task, ctid, spec):
        images = await self.images()
        if spec["release"] not in images.get(spec["distro"], []):
            raise ApiError("That system image is no longer offered.")
        mac = new_mac()
        conf = f"/run/rexeros/ct-{ctid}.conf"
        with open(conf, "w", encoding="utf-8") as handle:
            handle.write(build_config(ctid, spec["name"], spec["cores"], spec["memory"], mac))
        task.say(f"Downloading {spec['distro']} {spec['release']}")
        try:
            _, out = await make_from_image(ctid, conf, spec["distro"], spec["release"])
        finally:
            os.unlink(conf)
        task.say(out.strip()[-800:])
        # Unprivileged containers must be able to reach their own files.
        os.chmod(f"{LXC}/{ctid}", 0o711)
        # The template replaces the name with the ID, so set it again.
        await self.update(ctid, {"name": spec["name"]})
        if spec["autostart"]:
            await run("systemctl", "enable", f"lxc@{ctid}.service")
        if spec["start"]:
            await self.action(ctid, "start")
        task.say("Container is ready")

    async def _running(self, ctid):
        _, text = await run("lxc-info", "-n", str(ctid), "-H", "-s", check=False)
        return "RUNNING" in text

    async def action(self, ctid, action):
        self._config_path(ctid)
        unit, running = f"lxc@{ctid}.service", await self._running(ctid)
        if action == "start":
            if running:
                raise ApiError("The container is already running.")
            await run("systemctl", "reset-failed", unit, check=False)
            await run("systemctl", "start", unit)
            for _ in range(20):
                if await self._running(ctid):
                    return
                await asyncio.sleep(0.5)
            _, log = await run("journalctl", "-u", unit, "-n", "8", "--no-pager", "-o", "cat", check=False)
            raise ApiError(f"The container did not start: {log.strip()[-500:]}", 500)
        if not running:
            raise ApiError("The container is not running.")
        if action == "shutdown":
            await run("systemctl", "stop", unit, timeout=120)
        elif action == "reboot":
            await run("systemctl", "restart", unit, timeout=120)
        elif action == "stop":
            await run("lxc-stop", "-n", str(ctid), "-k")
        else:
            raise ApiError("Unknown action.")

    async def update(self, ctid, body):
        path = self._config_path(ctid)
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        now = parse_config("\n".join(lines))
        cores = check_int(body, "cores", 1, 128,
                          max(1, int(now.get("lxc.cgroup2.cpu.max", "100000").split()[0]) // 100000))
        memory = check_int(body, "memory", 64, 4 * 1024 * 1024,
                           int(now.get("lxc.cgroup2.memory.max", 536870912)) // 1048576)
        name = check_name(body.get("name", now.get("lxc.uts.name")))
        drop = ("lxc.cgroup2.cpu.max", "lxc.cgroup2.memory.max", "lxc.uts.name")
        lines = [ln for ln in lines if ln.partition("=")[0].strip() not in drop]
        lines += [f"lxc.uts.name = {name}", *limits(cores, memory)]
        with open(path + ".new", "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(path + ".new", path)
        if name != now.get("lxc.uts.name"):
            await asyncio.to_thread(write_hostname, f"{LXC}/{int(ctid)}/rootfs", name)
        if await self._running(ctid):
            await run("lxc-cgroup", "-n", str(ctid), "memory.max", str(memory * 1048576))
            await run("lxc-cgroup", "-n", str(ctid), "cpu.max", f"{cores * 100000} 100000")
        if "autostart" in body:
            await run("systemctl", "enable" if body["autostart"] else "disable", f"lxc@{ctid}.service")

    async def delete(self, ctid):
        self._config_path(ctid)
        if await self._running(ctid):
            raise ApiError("Stop the container before deleting it.")
        await run("systemctl", "disable", f"lxc@{ctid}.service", check=False)
        await run("lxc-destroy", "-n", str(ctid), timeout=300)
        await run("systemctl", "reset-failed", f"lxc@{int(ctid)}.service", check=False)
        shutil.rmtree(f"{SNAPSHOTS}/{int(ctid)}", ignore_errors=True)

    def fix_names(self):
        """Give containers made by version 0.1 the interface names the firewall uses."""
        for ctid in self.ids():
            with open(self._config_path(ctid), "r+", encoding="utf-8") as handle:
                if "lxc.net.0.veth.pair" not in handle.read():
                    handle.write(f"\nlxc.net.0.veth.pair = ct{ctid}\n")

    # --- archives: used by both snapshots and backups ----------------------
    async def export(self, ctid, target):
        """Pack a container into one file. A running one is paused meanwhile, so its files match."""
        self._config_path(ctid)
        running = await self._running(ctid)
        if running:
            await run("lxc-freeze", "-n", str(ctid))
        try:
            await self.pack(f"{LXC}/{int(ctid)}", target)
        finally:
            if running:
                await run("lxc-unfreeze", "-n", str(ctid))

    @staticmethod
    def pack_command(folder, target):
        return ["tar", "-C", folder, "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls", "-S",
                "-I", "zstd -T0 -3", "-cf", target, "."]

    async def pack(self, folder, target):
        try:
            await run(*self.pack_command(folder, target + ".part"), timeout=24 * 3600)
            await run("sync", target + ".part", timeout=600)  # or a power cut leaves a file that looks whole
            os.replace(target + ".part", target)
        finally:
            if os.path.exists(target + ".part"):
                os.unlink(target + ".part")

    async def import_(self, archive, ctid, same, name=None):
        """Unpack a container, replacing the one with this ID if there is one. A name makes it a new one."""
        folder, new, old = f"{LXC}/{int(ctid)}", f"{LXC}/{int(ctid)}.new", f"{LXC}/{int(ctid)}.old"
        exists = os.path.exists(folder)
        if exists and await self._running(ctid):
            raise ApiError("Shut the container down first.")
        shutil.rmtree(new, ignore_errors=True)
        os.mkdir(new, 0o711)
        try:
            await run("tar", "-C", new, "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls", "-p",
                      "-I", "zstd", "-xf", archive, timeout=24 * 3600)
            with open(f"{new}/config", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
            values = parse_config("\n".join(lines))
            wanted, name = name, values.get("lxc.uts.name", "container")
            fixed = {"lxc.rootfs.path": f"dir:{folder}/rootfs", "lxc.net.0.veth.pair": f"ct{int(ctid)}"}
            if wanted or not same:
                name = wanted or f"{name[:55]}-copy"
                # Its own identity, which also decides the address it is given.
                await asyncio.to_thread(write_inside, f"{new}/rootfs", "machine-id", "")
                fixed["lxc.net.0.hwaddr"] = new_mac()
            fixed["lxc.uts.name"] = name
            lines = [ln for ln in lines if ln.partition("=")[0].strip() not in fixed]
            with open(f"{new}/config", "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines + [f"{k} = {v}" for k, v in fixed.items()]) + "\n")
            await asyncio.to_thread(write_hostname, f"{new}/rootfs", name)
        except BaseException:
            shutil.rmtree(new, ignore_errors=True)
            raise
        if exists:
            shutil.rmtree(old, ignore_errors=True)
            os.rename(folder, old)
        os.rename(new, folder)
        if exists:
            await asyncio.to_thread(shutil.rmtree, old, True)

    # --- snapshots --------------------------------------------------------
    @staticmethod
    def _snapshot(ctid, name):
        return f"{SNAPSHOTS}/{int(ctid)}/{check_name(name)}.tar.zst"

    async def snapshots(self, ctid):
        self._config_path(ctid)
        found = []
        for name in os.listdir(f"{SNAPSHOTS}/{int(ctid)}") if os.path.isdir(f"{SNAPSHOTS}/{int(ctid)}") else []:
            if name.endswith(".tar.zst"):
                info = os.stat(f"{SNAPSHOTS}/{int(ctid)}/{name}")
                found.append({"name": name[:-8], "time": int(info.st_mtime), "size": info.st_size})
        return sorted(found, key=lambda s: s["time"])

    async def snapshot_create(self, ctid, name):
        path = self._snapshot(ctid, name)
        self._config_path(ctid)
        if os.path.exists(path):
            raise ApiError("A snapshot with that name already exists.")
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        await self.export(ctid, path)

    async def snapshot_restore(self, ctid, name):
        path = self._snapshot(ctid, name)
        self._config_path(ctid)
        if not os.path.exists(path):
            raise ApiError("There is no such snapshot.", 404)
        await self.import_(path, ctid, True)

    async def snapshot_delete(self, ctid, name):
        path = self._snapshot(ctid, name)
        if not os.path.exists(path):
            raise ApiError("There is no such snapshot.", 404)
        os.unlink(path)

    async def shell_command(self, ctid):
        self._config_path(ctid)
        if not await self._running(ctid):
            raise ApiError("Start the container to open its console.")
        return ["lxc-attach", "-n", str(ctid), "--clear-env", "-v", "TERM=xterm-256color", "-v", "HOME=/root",
                "--", "/bin/sh", "-c", "cd; command -v bash >/dev/null && exec bash -l; exec sh -l"]
