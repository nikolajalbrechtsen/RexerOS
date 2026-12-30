"""Places for VM disks and backups: the system disk ("local") and ZFS pools."""
import glob
import json
import os
import re
import shutil

from .util import ApiError, DATA_DIR, load_json, run, save_json

FILE = f"{DATA_DIR}/storages.json"
MOUNTS = "/mnt/rexeros"
POOL_RE = re.compile(r"[a-z][a-z0-9-]{1,30}")
RESERVED = re.compile(r"local|mirror.*|raidz.*|draid.*|spare.*|log|cache|special|dedup|c[0-9].*|root|rexeros")
LAYOUTS = {"stripe": (1, []), "mirror": (2, ["mirror"]), "raidz1": (3, ["raidz1"]), "raidz2": (4, ["raidz2"])}
ARC = "/sys/module/zfs/parameters/zfs_arc_max"


def free_disks(tree):
    """Whole disks with nothing on them, from lsblk's JSON."""
    found = []
    for disk in tree["blockdevices"]:
        if (disk["type"] == "disk" and not disk.get("children") and not disk["ro"] and not disk["fstype"]
                and not any(disk["mountpoints"] or []) and disk["size"] >= 1 << 30
                and not disk["name"].startswith(("zram", "loop", "nbd"))):
            found.append({"path": disk["path"], "size": disk["size"], "model": (disk["model"] or "").strip()})
    return found


class Storages:
    def __init__(self, path=FILE):
        self._path = path
        self._pools = load_json(path, [])

    def names(self):
        return ["local", *self._pools]

    def folder(self, name, kind):
        """The folder for "images" or "backups" on a storage, if it is really there."""
        if name == "local":
            base = DATA_DIR
        elif name in self._pools:
            base = f"{MOUNTS}/{name}"
            if not os.path.ismount(base):
                raise ApiError(f"The ZFS pool {name} is not available.", 503)
        else:
            raise ApiError("There is no such storage.")
        path = f"{base}/{kind}"
        os.makedirs(path, mode=0o711, exist_ok=True)
        return path

    def of(self, path):
        """Which storage a file is on."""
        for name in self._pools:
            if path.startswith(f"{MOUNTS}/{name}/"):
                return name
        return "local"

    async def prepare(self):
        """Leave most memory to the guests: ZFS may cache in a tenth of it."""
        if self._pools and os.path.exists(ARC):
            total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            with open(ARC, "w", encoding="ascii") as handle:
                handle.write(str(max(1 << 30, total // 10)))

    async def list(self):
        usage = shutil.disk_usage(DATA_DIR)
        result = [{"name": "local", "kind": "system disk", "total": usage.used + usage.free, "used": usage.used,
                   "health": "ONLINE"}]
        for name in self._pools:
            item = {"name": name, "kind": "zfs", "total": 0, "used": 0, "health": "MISSING", "detail": ""}
            code, out = await run("zfs", "list", "-Hp", "-o", "used,avail", name, check=False)
            if not code:
                used, avail = map(int, out.split())
                item.update(used=used, total=used + avail)
                item["health"] = (await run("zpool", "list", "-H", "-o", "health", name))[1].strip()
                item["detail"] = (await run("zpool", "status", name))[1]
            result.append(item)
        return result

    async def disks(self):
        _, out = await run("lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,MODEL,FSTYPE,MOUNTPOINTS,RO")
        return free_disks(json.loads(out))

    async def create_pool(self, body):
        name, layout, disks = body.get("name"), body.get("layout"), body.get("disks")
        if not isinstance(name, str) or not POOL_RE.fullmatch(name) or RESERVED.fullmatch(name):
            raise ApiError("Choose another pool name: 2 to 31 lowercase letters, numbers and dashes.")
        if name in self._pools:
            raise ApiError("That pool already exists.")
        if layout not in LAYOUTS:
            raise ApiError("Choose a layout.")
        if not isinstance(disks, list) or len(set(map(str, disks))) != len(disks):
            raise ApiError("Choose the disks.")
        least, words = LAYOUTS[layout]
        if len(disks) < least:
            raise ApiError(f"This layout needs at least {least} disks.")
        offered = {d["path"]: d.get("size") for d in await self.disks()}  # never touches a disk with data on it
        if not set(disks) <= set(offered):
            raise ApiError("One of these disks is in use or already holds data.")
        await run("modprobe", "zfs")
        # Names that survive a changed cable order, where the system knows them.
        stable = {os.path.realpath(p): p for p in sorted(glob.glob("/dev/disk/by-id/*"))}
        # ZFS wants to be forced when sizes differ; the smallest disk then decides. They are known to be empty.
        force = ["-f"] if len({offered[d] for d in disks}) > 1 else []
        await run("zpool", "create", *force, "-o", "ashift=12", "-o", "autotrim=on", "-O", "compression=lz4", "-O", "atime=off",
                  "-O", "xattr=sa", "-O", "acltype=posixacl", "-m", f"{MOUNTS}/{name}", name, *words,
                  *(stable.get(d, d) for d in disks), timeout=180)
        os.chmod(f"{MOUNTS}/{name}", 0o711)
        self._pools.append(name)
        save_json(self._path, self._pools)
        await run("systemctl", "enable", "--now", f"zfs-scrub-monthly@{name}.timer", check=False)
        await self.prepare()

    async def scrub(self, name):
        self._known(name)
        await run("zpool", "scrub", name)

    def _known(self, name):
        if name not in self._pools:
            raise ApiError("There is no such pool.", 404)

    async def destroy_pool(self, name):
        self._known(name)
        for kind in ("images", "backups"):
            if os.listdir(self.folder(name, kind)):
                raise ApiError(f"The pool still holds {'VM disks' if kind == 'images' else 'backups'}. "
                               "Delete those first.")
        await run("systemctl", "disable", "--now", f"zfs-scrub-monthly@{name}.timer", check=False)
        _, out = await run("zpool", "list", "-vHPL", name)
        parts = [word for line in out.splitlines() for word in line.split()[:1] if word.startswith("/dev/")]
        await run("zpool", "destroy", name, timeout=120)
        for part in parts:  # clear this pool's own disks, so they can be chosen again
            _, parent = await run("lsblk", "-ndo", "PKNAME", part, check=False)
            await run("wipefs", "-a", part, check=False)
            if parent.strip():
                await run("wipefs", "-a", f"/dev/{parent.strip()}", check=False)
        self._pools.remove(name)
        save_json(self._path, self._pools)
