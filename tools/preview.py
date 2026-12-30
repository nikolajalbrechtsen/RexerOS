#!/usr/bin/env python3
"""Serve the dashboard with sample data on http://localhost:8010, for design work.

Sign in as root with the password "preview". Nothing here touches real guests.
The text consoles echo what you type; a VM console needs a VNC socket: preview.py /path/to/vnc.sock
"""
import pathlib
import sys
import tempfile
import time

from aiohttp import web

ROOT = pathlib.Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
from rexeros import apps, cluster, firewall, passthrough, server, storage, updates, util  # noqa: E402
from rexeros.auth import Auth  # noqa: E402

GB = 1 << 30


def guest(number, kind, name, status="running", **extra):
    return {"id": number, "kind": kind, "name": name, "status": status, "os": "linux", "role": "user", "cores": 2,
            "memory": 4 * GB, "autostart": True, "iso": None, "firmware": "bios", "bridge": "vmbr0",
            "mac": f"52:54:00:00:00:{number % 256:02x}", "cpu": 7.0, "memory_used": int(1.4 * GB), "disk_size": 40 * GB, "pci": [], "cpu_type": "host",
            "disk_used": 9 * GB, "ip": f"192.168.1.{number % 250}" if status == "running" else None, **extra}


VMS = [guest(100, "vm", "windows-11", os="windows", firmware="uefi", cores=4, memory=8 * GB, memory_used=5 * GB,
             disk_size=100 * GB, disk_used=46 * GB, cpu=12.0, pci=["0000:01:00.0", "0000:01:00.1"]),
       guest(101, "vm", "ubuntu-server"), guest(103, "vm", "debian-test", "stopped", cpu=0, memory_used=0)]
CTS = [guest(200, "container", "web-proxy", memory=GB // 2, memory_used=GB // 9, cores=1),
       guest(201, "container", "test-db", "stopped", memory=GB, cpu=0, memory_used=0),
       guest(202, "container", "home-assistant", app="home-assistant"),
       guest(203, "container", "pihole", "stopped", app="pihole", cpu=0, memory_used=0)]


class Guests:
    def __init__(self, items):
        self.items = items

    async def list(self):
        return self.items

    async def vnc_socket(self, _number):
        if len(sys.argv) < 2:
            raise util.ApiError("The preview has no VM screen.")
        return sys.argv[1]

    async def shell_command(self, _number):
        return ["/bin/cat"]

    async def snapshots(self, _number):
        return [{"name": "before-update", "time": time.time() - 90000}, {"name": "clean-install", "time": time.time() - 9000}]

    async def images(self):
        return {"debian": ["trixie", "bookworm"], "alpine": ["edge", "3.22"]}


class PreviewSystem:
    def sample_cpu(self):
        pass

    def info(self):
        return {"hostname": "rexer-01", "version": (ROOT / "VERSION").read_text().strip(), "kernel": "6.12-amd64",
                "cpu_model": "Sample processor", "cpu_id": "sample", "cores": 16, "cpu": 23.0, "load": 1.2, "memory": 32 * GB,
                "memory_used": 18 * GB, "disk": 2000 * GB, "disk_used": 800 * GB, "uptime": 273600, "kvm": True,
                "time": time.time()}

    async def network(self):
        return {"gateway": "192.168.1.1", "interfaces": [
            {"name": "enp3s0", "mac": "52:54:00:aa:00:01", "up": True, "bridge": "vmbr0", "is_bridge": False,
             "guest": False, "addresses": []},
            {"name": "vmbr0", "mac": "52:54:00:aa:00:01", "up": True, "bridge": None, "is_bridge": True,
             "guest": False, "addresses": ["192.168.1.50/24"]}]}


class PreviewApps(apps.Apps):
    def base_due(self, now=None):
        return False

    async def overview(self, guests, secrets_too=True):
        data = await super().overview([], secrets_too)
        data["installed"] = [{**self.catalog[i], "id": str(n), "app": i, "guest": i, "state": s, "port": 1, "env": {"ADMIN_PASSWORD": "sample"},
                              "url": f"http://192.168.1.150:{self.catalog[i]['settings'][0]['default']}"}
                             for n, i, s in ((202, "home-assistant", "running"), (203, "pihole", "stopped"))]
        return data


class PreviewStorages(storage.Storages):
    def names(self):
        return ["local", "tank"]

    def folder(self, name, kind):
        path = pathlib.Path(TEMP, name, kind)
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    async def list(self):
        return [{"name": "local", "kind": "folder", "total": 2000 * GB, "used": 800 * GB},
                {"name": "tank", "kind": "zfs", "total": 8000 * GB, "used": 2100 * GB, "health": "ONLINE",
                 "detail": "  pool: tank\n state: ONLINE\nerrors: No known data errors"}]

    async def disks(self):
        return [{"path": f"/dev/sd{c}", "size": 4000 * GB, "model": "Sample disk"} for c in "de"]


class PreviewFirewall(firewall.Firewall):
    async def sync(self, _guests):
        pass


class PreviewCluster(cluster.Cluster):
    def __init__(self):
        super().__init__("rexer-01", f"{TEMP}/cluster.json")
        node = {"cpu": 9.0, "cores": 8, "memory": 16 * GB, "memory_used": 5 * GB, "disk": 1000 * GB, "disk_used": 120 * GB, "uptime": 90000}
        self.data = {"me": "aaaaaaaa", "secret": "0" * 64, "rev": 1, "members": {
            n: {"name": name, "address": a, "fingerprint": "0" * 64}
            for n, name, a in (("aaaaaaaa", "rexer-01", "192.168.1.50"), ("bbbbbbbb", "rexer-02", "192.168.1.51"), ("cccccccc", "rexer-03", "192.168.1.52"))}}
        self.status = {"bbbbbbbb": {"name": "rexer-02", "online": True, "version": "0.4.0", "node": node, "storages": ["local", "tank"], "cpu_id": "sample",
                                    "guests": [guest(100, "vm", "mail-server"), guest(102, "container", "jellyfin", app="jellyfin")]},
                       "cccccccc": {"name": "rexer-03", "online": False, "error": "rexer-03 is not answering.", "guests": []}}

    def fingerprint(self):
        return "3dfa0c1b" * 8

    async def poll(self):
        pass


class PreviewBackups(server.Backups):
    def list(self):
        return [{"guest": n, "kind": k, "guest_name": name, "time": time.time() - age, "size": size, "job": None,
                 "name": f"{n}-20261230T020000", "storage": "tank"}
                for n, k, name, age, size in ((101, "vm", "ubuntu-server", 30000, 4 * GB), (200, "container", "web-proxy", 30100, GB // 5),
                                              (101, "vm", "ubuntu-server", 116400, 4 * GB))]


class PreviewUpdates(updates.Updates):
    async def running(self):
        return False

    async def _restart_needed(self):
        return True


class PreviewPassthrough(passthrough.Passthrough):
    async def scan(self):
        rows = (("0000:00:02.0", "030000", 1, "Sample onboard graphics", "VGA compatible controller", None, "i915"),
                ("0000:01:00.0", "030000", 12, "Sample graphics card", "VGA compatible controller", None, "vfio-pci"),
                ("0000:01:00.1", "040300", 12, "Sample graphics card audio", "Audio device", None, "vfio-pci"),
                ("0000:02:00.0", "010802", 13, "Sample NVMe disk", "Non-Volatile memory controller", "A disk with data on it is connected to it.", "nvme"),
                ("0000:03:00.0", "020000", 14, "Sample network card", "Ethernet controller", "The server's network uses it.", "igc"))
        return {a: {"address": a, "class": c, "id": "1:1", "driver": drv, "group": grp, "used": used, "reserved": drv == "vfio-pci",
                    "name": name, "type": kind} for a, c, grp, name, kind, used, drv in rows}

    async def overview(self, vms):
        return {**await super().overview(vms), "iommu": True, "missing": []}


TEMP = tempfile.mkdtemp(prefix="rexeros-preview-")
server.Backups = PreviewBackups
vms, tasks = Guests(VMS), util.Tasks()
done = util.Task("Create container web-proxy")
done.state = "ok"
done.say("Container is ready")
tasks.items.append(done)
state = server.State(vms, Guests(CTS), PreviewSystem(), PreviewApps(None, vms, str(ROOT / "catalog")),
                     Auth(check=lambda _user, password: password == "preview", path=f"{TEMP}/users.json"), tasks,
                     PreviewStorages(f"{TEMP}/storage.json"), PreviewFirewall(f"{TEMP}/firewall.json"), f"{TEMP}/jobs.json",
                     PreviewUpdates("0.4.0", f"{TEMP}/updates.json", f"{TEMP}/update", f"{TEMP}/token"), PreviewPassthrough(f"{TEMP}/vfio"), PreviewCluster())
state.updates.data.update(checked=time.time() - 4000, packages=["libssl3", "openssl", "linux-image-amd64"],
                          latest={"version": "0.4.1", "notes": "Sample notes", "size": 1, "url": ""})
rule = {"protocol": "tcp", "ports": "443", "source": "", "note": "Website"}
state.firewall.data["guests"]["101"] = {"enabled": True, "rules": [rule, {**rule, "ports": "22", "source": "192.168.1.0/24", "note": "SSH"}]}
state.backups.jobs = [{"id": "a1", "guests": "all", "time": "02:00", "days": [0, 1, 2, 3, 4, 5, 6], "storage": "tank", "keep": 7,
                       "enabled": True, "last": time.time(), "result": {"text": "OK", "ok": True, "time": time.time() - 30000}}]
web.run_app(server.make_app(state), host="127.0.0.1", port=8010, print=lambda *_: print("http://localhost:8010"),
            shutdown_timeout=1)
