"""Backups of VMs and containers, by hand or on a schedule.

Each backup is one folder on a storage: backups/<id>-<time>/ with meta.json and the guest's data.
It gets its final name only when complete, so an interrupted backup is never offered for restore.
"""
import asyncio
import datetime
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time

from .containers import LXC
from .oldapps import KEYS, ROOT as APPS_ROOT, VMID
from .util import ApiError, DATA_DIR, load_json, run, save_json

FILE = f"{DATA_DIR}/backup-jobs.json"
NAME_RE = re.compile(r"\d{1,9}-\d{8}T\d{6}")
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
log = logging.getLogger("rexeros")


def last_due(job, now):
    """The latest moment up to now at which this job should have started."""
    hour, minute = map(int, job["time"].split(":"))
    for back in range(8):
        day = now - datetime.timedelta(days=back)
        due = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if due <= now and due.weekday() in job["days"]:
            return due.timestamp()
    return 0


def to_prune(backups, job, keep):
    """Backups a job no longer needs. Those made by hand or by other jobs are left alone."""
    mine = {}
    for item in sorted(backups, key=lambda b: b["time"], reverse=True):
        if item.get("job") == job:
            mine.setdefault(item["guest"], []).append(item)
    return [item for items in mine.values() for item in items[keep:]]


def checksums(folder):
    result = {}
    for name in sorted(os.listdir(folder)):
        if name != "meta.json":
            with open(f"{folder}/{name}", "rb") as handle:
                result[name] = hashlib.file_digest(handle, "sha256").hexdigest()
    return result


class Backups:
    def __init__(self, storages, vms, containers, busy, tasks, new_id, free_id, path=FILE):
        self.storages, self.vms, self.containers = storages, vms, containers
        self.busy, self.tasks, self.new_id, self.free_id = busy, tasks, new_id, free_id
        self._path = path
        self.jobs = load_json(path, [])
        self._lock = asyncio.Lock()  # one at a time, to go easy on the disks
        self._using = set()

    # --- backups ----------------------------------------------------------
    def list(self):
        found = []
        for storage in self.storages.names():
            try:
                folder = self.storages.folder(storage, "backups")
            except ApiError:
                continue
            for name in os.listdir(folder):
                if NAME_RE.fullmatch(name):
                    try:
                        with open(f"{folder}/{name}/meta.json", encoding="utf-8") as handle:
                            meta = json.load(handle)
                            meta.pop("sha256", None)
                            found.append({**meta, "name": name, "storage": storage})
                    except (OSError, ValueError):
                        continue
        return sorted(found, key=lambda b: b["time"], reverse=True)

    def _find(self, storage, name):
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ApiError("There is no such backup.", 404)
        path = f"{self.storages.folder(storage, 'backups')}/{name}"
        if not os.path.isfile(f"{path}/meta.json"):
            raise ApiError("There is no such backup.", 404)
        with open(f"{path}/meta.json", encoding="utf-8") as handle:
            return path, json.load(handle)

    async def _guest(self, number):
        for api in (self.vms, self.containers):
            for guest in await api.list():
                if guest["id"] == number:
                    return guest
        raise ApiError(f"There is no guest with ID {number}.", 404)

    async def create(self, task, number, storage, job=None):
        async with self._lock:
            guest = await self._guest(number)
            with self.busy.hold(number, f"backup of {guest['name']}"):
                await self._create(task, guest, storage, job)

    async def _create(self, task, guest, storage, job):
        folder = self.storages.folder(storage, "backups")
        now = datetime.datetime.now()
        while os.path.exists(f"{folder}/{guest['id']}-{now:%Y%m%dT%H%M%S}"):  # one per second, also when clocks go back
            await asyncio.sleep(1)
            now += datetime.timedelta(seconds=1)
        name = f"{guest['id']}-{now:%Y%m%dT%H%M%S}"
        part = f"{folder}/.{name}.part"
        if guest["kind"] == "vm":
            need = guest["disk_used"] * (2 if guest["status"] != "stopped" else 1)
        else:
            _, out = await run("du", "-sxB1", f"{LXC}/{guest['id']}", timeout=600)
            need = int(out.split()[0])
        if need + (1 << 30) > shutil.disk_usage(folder).free:
            raise ApiError(f"There may not be enough free space on {storage} for this backup.", 507)
        task.say(f"Backing up {guest['name']} to {storage}")
        os.mkdir(part, 0o711)  # QEMU writes the live copy, so it must be able to get in
        try:
            if guest["kind"] == "vm":
                await self.vms.export(guest["id"], part, task)
                if guest["id"] == VMID:
                    items = [p for p in (APPS_ROOT, KEYS) if os.path.isdir(p)]
                    await run("tar", "-C", "/", "-cf", f"{part}/apps.tar", *(p.lstrip("/") for p in items))
            else:
                await self.containers.export(guest["id"], f"{part}/container.tar.zst")
            for item in os.listdir(part):
                os.chown(f"{part}/{item}", 0, 0)
                os.chmod(f"{part}/{item}", 0o600)
            size = sum(os.stat(f"{part}/{f}").st_size for f in os.listdir(part))
            sums = await asyncio.to_thread(checksums, part)
            with open(f"{part}/meta.json", "w", encoding="utf-8") as handle:
                json.dump({"guest": guest["id"], "kind": guest["kind"], "guest_name": guest["name"],
                           "time": int(now.timestamp()), "size": size, "job": job,
                           "autostart": guest["autostart"], "sha256": sums}, handle)
            await run("sync", "-f", part, timeout=600)
            os.chmod(part, 0o700)
            os.rename(part, f"{folder}/{name}")
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise
        task.say(f"Saved, {size / (1 << 20):.0f} MB")

    async def delete(self, storage, name):
        path, _ = self._find(storage, name)
        if path in self._using:
            raise ApiError("This backup is being restored.", 409)
        await asyncio.to_thread(shutil.rmtree, path)

    def check_restore(self, body):
        path, meta = self._find(body.get("storage"), body.get("name"))
        target = str(body.get("target") or "local")
        if target not in self.storages.names():
            raise ApiError("There is no such storage.")
        copy = bool(body.get("copy"))
        if copy and meta["guest"] == VMID:
            raise ApiError("The apps VM can only be restored in place.")
        return path, meta, target, copy

    async def restore(self, task, path, meta, target, copy):
        self._using.add(path)
        number = await self.new_id() if copy else meta["guest"]
        try:
            async with self._lock:
                with self.busy.hold(number, f"restore of {meta['guest_name']}"):
                    task.say("Checking the backup")
                    if await asyncio.to_thread(checksums, path) != meta["sha256"]:
                        raise ApiError("This backup is damaged. Nothing was changed.")
                    task.say(f"Restoring {meta['guest_name']} as {number}")
                    if meta["kind"] == "vm":
                        await self._restore_vm(path, meta, number, target, copy)
                    else:
                        if number in [v["id"] for v in await self.vms.list()]:
                            raise ApiError(f"ID {number} now belongs to a VM. Restore as a copy instead.")
                        await self.containers.import_(f"{path}/container.tar.zst", number, not copy)
                        if meta.get("autostart") and not copy:
                            await run("systemctl", "enable", f"lxc@{number}.service")
            task.say("Restored. It is switched off; start it when you are ready.")
        finally:
            self._using.discard(path)
            if copy:
                self.free_id(number)

    async def _restore_vm(self, path, meta, number, target, copy):
        if number in self.containers.ids():
            raise ApiError(f"ID {number} now belongs to a container. Restore as a copy instead.")
        current = next((v for v in await self.vms.list() if v["id"] == number), None)
        kept = None
        if current:
            if current["status"] != "stopped":
                raise ApiError("Shut the VM down before restoring over it.")
            # Keep the present VM until the restore has worked.
            kept = f"{os.path.dirname(current['disk_path'])}/.{number}-before-restore-{int(time.time())}"
            os.mkdir(kept, 0o700)
            seed = current["disk_path"].replace(".qcow2", "-seed.iso")
            moved = [current["disk_path"], *([seed] if os.path.exists(seed) else [])]
            xml = await self.vms.definition(number)
            for item in moved:
                os.rename(item, f"{kept}/{os.path.basename(item)}")
        try:
            if current:
                await self.vms.undefine(number)
            await self.vms.import_(path, number, target, not copy)
        except BaseException:
            if current:
                for item in moved:
                    os.rename(f"{kept}/{os.path.basename(item)}", item)
                await self.vms.define(xml, current["autostart"])
                shutil.rmtree(kept, ignore_errors=True)
            raise
        if meta.get("autostart") and not copy:
            await self.vms.update(number, {"autostart": True})
        if kept:
            shutil.rmtree(kept, ignore_errors=True)
        if number == VMID and os.path.exists(f"{path}/apps.tar"):
            shutil.rmtree(APPS_ROOT, ignore_errors=True)
            await run("tar", "-C", "/", "-xpf", f"{path}/apps.tar")

    # --- schedules --------------------------------------------------------
    def _parse_job(self, body):
        guests, days = body.get("guests"), body.get("days")
        if guests != "all" and not (isinstance(guests, list) and guests and all(type(g) is int for g in guests)):
            raise ApiError("Choose what to back up.")
        if not isinstance(body.get("time"), str) or not TIME_RE.fullmatch(body["time"]):
            raise ApiError("Enter a time such as 02:00.")
        if not isinstance(days, list) or not days or not all(type(d) is int and 0 <= d <= 6 for d in days):
            raise ApiError("Choose at least one day.")
        if body.get("storage") not in self.storages.names():
            raise ApiError("There is no such storage.")
        keep = body.get("keep")
        if type(keep) is not int or not 1 <= keep <= 365:
            raise ApiError("Keep between 1 and 365 backups.")
        return {"guests": guests if guests == "all" else sorted(set(guests)), "time": body["time"],
                "days": sorted(set(days)), "storage": body["storage"], "keep": keep,
                "enabled": bool(body.get("enabled", True))}

    def add_job(self, body):
        self.jobs.append({"id": secrets.token_hex(4), **self._parse_job(body), "last": time.time(), "result": None})
        save_json(self._path, self.jobs)

    def _job(self, job_id):
        job = next((j for j in self.jobs if j["id"] == job_id), None)
        if not job:
            raise ApiError("There is no such schedule.", 404)
        return job

    def change_job(self, job_id, body):
        job = self._job(job_id)
        job.update(self._parse_job({**job, **body}), last=time.time())
        save_json(self._path, self.jobs)

    def remove_job(self, job_id):
        self.jobs.remove(self._job(job_id))
        save_json(self._path, self.jobs)

    def start_job(self, job_id):
        job = self._job(job_id)
        job["last"] = time.time()
        save_json(self._path, self.jobs)
        return self.tasks.start("Scheduled backup", self._run_job, dict(job))

    async def _run_job(self, task, job):
        present = [g["id"] for api in (self.vms, self.containers) for g in await api.list()]
        wanted = present if job["guests"] == "all" else job["guests"]
        failed = []
        for number in wanted:
            try:
                await self.create(task, number, job["storage"], job["id"])
            except Exception as err:  # one bad guest must not stop the others
                failed.append(str(number))
                task.say(f"Backup of {number} failed: {getattr(err, 'message', repr(err))}")
        # Old backups go only for guests whose new backup worked.
        for item in to_prune(self.list(), job["id"], job["keep"]):
            if str(item["guest"]) not in failed and item["storage"] == job["storage"]:
                await self.delete(item["storage"], item["name"])
                task.say(f"Removed old backup {item['name']}")
        result = f"Failed for {', '.join(failed)}" if failed else "OK"
        for live in self.jobs:
            if live["id"] == job["id"]:
                live["result"] = {"text": result, "ok": not failed, "time": time.time()}
                save_json(self._path, self.jobs)
        if failed:
            raise ApiError(result)

    def tick(self, now=None):
        """Start schedules that are due, also when the server was off at the time."""
        now = now or datetime.datetime.now()
        for job in list(self.jobs):
            if job["enabled"] and job["last"] < last_due(job, now):
                log.info("Starting scheduled backup %s", job["id"])
                self.start_job(job["id"])

    def clean(self):
        """Remove what an interrupted backup left behind."""
        for storage in self.storages.names():
            try:
                folder = self.storages.folder(storage, "backups")
            except ApiError:
                continue
            for name in os.listdir(folder):
                if name.startswith(".") and name.endswith(".part"):
                    shutil.rmtree(f"{folder}/{name}", ignore_errors=True)
