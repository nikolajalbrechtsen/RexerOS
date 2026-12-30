"""Moving guests to another server of the cluster.

The server that has the guest does the work. A guest that is off is sent as one stream and is only
deleted here after the other server has all of it. A running VM moves with libvirt's live migration,
whose connections travel through the ordinary port 8006.
"""
import asyncio
import os
import re
import secrets
import shutil
import time

import aiohttp
from aiohttp import WSMsgType, web

from .containers import LXC, SNAPSHOTS
from .oldapps import VMID
from .util import ApiError, DATA_DIR, check_int, check_name, run

SOCKETS = "/run/rexeros-move"  # QEMU's AppArmor profile lets it in here
LIBVIRT = "/run/libvirt/libvirt-sock"
CHUNK = 1 << 20
TOKEN_RE = re.compile(r"[0-9a-f]{16}")


def make_socket_folder(token):
    """The same path on both servers; only root and QEMU get in."""
    import pwd
    os.makedirs(SOCKETS, mode=0o711, exist_ok=True)
    folder = f"{SOCKETS}/{token}"
    os.mkdir(folder, 0o700)
    user = pwd.getpwnam("libvirt-qemu")
    os.chown(folder, user.pw_uid, user.pw_gid)
    return folder


async def qemu_version():
    """Major and minor version as one number: 10.0 is 10000. Patch versions make no difference to moving."""
    major, minor = re.search(r"version (\d+)\.(\d+)", (await run("qemu-system-x86_64", "--version"))[1]).groups()
    return int(major) * 1000 + int(minor)


async def splice(ws, reader, writer):
    """Carry bytes both ways between a WebSocket and a socket until either side ends."""
    async def outward():
        while data := await reader.read(CHUNK):
            await ws.send_bytes(data)

    async def inward():
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                writer.write(message.data)
                await writer.drain()

    jobs = [asyncio.ensure_future(outward()), asyncio.ensure_future(inward())]
    try:
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        writer.close()
        await ws.close()


class Moves:
    def __init__(self, st):
        self.st = st
        self.incoming = {}

    # --- the receiving side -----------------------------------------------
    async def begin(self, sender, body):
        st = self.st
        kind, name, storage = body.get("kind"), check_name(body.get("name")), str(body.get("storage") or "local")
        if kind not in ("vm", "container"):
            raise ApiError("Unknown kind of guest.")
        need, live = check_int(body, "need", 0, 1 << 60), bool(body.get("live"))
        place = st.storages.folder(storage, "images") if kind == "vm" else LXC
        if shutil.disk_usage(place).free < need + (2 << 30):
            raise ApiError("there is not enough free space for this guest.", 507)
        if live and body.get("iso") and not os.path.isfile(f"{DATA_DIR}/isos/{os.path.basename(str(body['iso']))}"):
            raise ApiError("the disc image in the VM's drive is missing there. Eject it first.")
        if live and await qemu_version() < check_int(body, "qemu", 0, 1 << 30):
            raise ApiError("its virtualization software is older. Update it first, or move the VM while it is off.")
        rules = body.get("firewall")
        number, token = await st.next_id(check_int(body, "id", 100, 999999999)), secrets.token_hex(8)
        move = self.incoming[token] = {"from": sender, "id": number, "kind": kind, "storage": storage, "live": live,
                                       "autostart": bool(body.get("autostart")), "ready": False, "active": 0, "time": time.monotonic()}
        st.busy.jobs[number] = f"receiving {name}"
        reply = {"move": token, "id": number}
        try:
            if rules and rules.get("enabled"):
                await st.firewall.set_guest(number, rules)
            if live:
                make_socket_folder(token)
                reply["disk"] = move["disk"] = f"{place}/{number}.qcow2"
                if os.path.exists(move["disk"]):
                    move["disk"] = None  # not ours to delete
                    raise ApiError(f"a disk for VM {number} already exists there.")
                await run("qemu-img", "create", "-q", "-f", "qcow2", move["disk"], str(check_int(body, "disk_size", 1, 1 << 60)))
        except BaseException:
            await self.abort(token, sender)
            raise
        return reply

    def _get(self, token, sender):
        move = self.incoming.get(token)
        if not move or move["from"] != sender:
            raise ApiError("There is no such move.", 404)
        move["time"] = time.monotonic()
        return move

    async def receive(self, token, sender, content, snapshot=None):
        """Take in a container, a VM's files, or one of a container's snapshots."""
        move = self._get(token, sender)
        number, st = move["id"], self.st
        move["active"] += 1
        work = f"{st.storages.folder(move['storage'], 'images') if move['kind'] == 'vm' else DATA_DIR}/.incoming-{token}"
        os.makedirs(work, mode=0o700, exist_ok=True)
        try:
            if move["kind"] == "vm":
                proc = await asyncio.create_subprocess_exec("tar", "-C", work, "-I", "zstd", "-xf", "-", stdin=asyncio.subprocess.PIPE,
                                                            stderr=asyncio.subprocess.PIPE)
                try:
                    async for chunk in content.iter_chunked(CHUNK):
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                    _, errors = await proc.communicate()
                except BrokenPipeError:
                    _, errors = await proc.communicate()
                finally:
                    if proc.returncode is None:
                        proc.kill()
                if proc.returncode:
                    raise ApiError(f"the files did not arrive. {errors.decode(errors='replace')[-300:]}", 500)
                await st.vms.import_(work, number, move["storage"], True, moved=True)
            else:
                path = f"{work}/{'snapshot' if snapshot else 'data'}.tar.zst"
                with open(path, "wb") as handle:
                    async for chunk in content.iter_chunked(CHUNK):
                        await asyncio.to_thread(handle.write, chunk)
                if snapshot:
                    os.makedirs(f"{SNAPSHOTS}/{number}", mode=0o700, exist_ok=True)
                    await run("mv", path, f"{SNAPSHOTS}/{number}/{check_name(snapshot)}.tar.zst", timeout=3600)
                else:
                    await st.containers.import_(path, number, True)
            # The other server deletes its copy after this answer, so a power cut here must not lose the guest.
            await run("sync", timeout=3600)
            if not snapshot:
                move["ready"] = True
        finally:
            move["active"] -= 1
            move["time"] = time.monotonic()
            await asyncio.to_thread(shutil.rmtree, work, True)

    async def tunnel(self, token, sender, which, request):
        move = self._get(token, sender)
        path = {"libvirt": LIBVIRT, "ram": f"{SOCKETS}/{token}/ram", "disk": f"{SOCKETS}/{token}/disk"}.get(which)
        if not move["live"] or not path:
            raise ApiError("There is no such connection.", 404)
        reader, writer = await asyncio.open_unix_connection(path, limit=4 * CHUNK)
        ws = web.WebSocketResponse(max_msg_size=0, compress=False)
        move["active"] += 1
        try:
            await ws.prepare(request)
            await splice(ws, reader, writer)
        finally:
            writer.close()
            move["active"] -= 1
            move["time"] = time.monotonic()
        return ws

    async def finish(self, token, sender, start):
        """The other server has let go of the guest: it now belongs here."""
        move, st = self._get(token, sender), self.st
        number, api = move["id"], st.vms if move["kind"] == "vm" else st.containers
        if not move["ready"] and not move["live"]:
            raise ApiError("the guest has not arrived.", 409)
        self._drop(token)
        if move["autostart"]:
            await api.update(number, {"autostart": True})
        if start:
            await api.action(number, "start")
        await st.refresh()

    async def abort(self, token, sender):
        """The guest stays where it was, so remove what has arrived."""
        move, st = self._get(token, sender), self.st
        number = move["id"]
        self._drop(token)
        if move["ready"]:
            await (st.vms if move["kind"] == "vm" else st.containers).delete(number)
        elif move.get("disk") and number not in [v["id"] for v in await st.vms.list()] and os.path.exists(move["disk"]):
            os.unlink(move["disk"])
        elif move["kind"] == "container" and number not in st.containers.ids():
            shutil.rmtree(f"{SNAPSHOTS}/{number}", ignore_errors=True)
        await st.firewall.forget(number)
        await st.refresh()

    def _drop(self, token):
        move = self.incoming.pop(token)
        self.st.busy.jobs.pop(move["id"], None)
        self.st.reserved.discard(move["id"])
        shutil.rmtree(f"{SOCKETS}/{token}", ignore_errors=True)

    def tidy(self):
        """At startup: remove what a move left behind that was cut off by a restart."""
        folders = [DATA_DIR]
        for storage in self.st.storages.names():
            try:
                folders.append(self.st.storages.folder(storage, "images"))
            except ApiError:
                continue
        for folder in folders:
            for name in os.listdir(folder):
                if name.startswith((".incoming-", ".outgoing-")):
                    shutil.rmtree(f"{folder}/{name}", ignore_errors=True)
        for name in os.listdir(LXC):  # half-unpacked containers
            if re.fullmatch(r"\d+\.new", name):
                shutil.rmtree(f"{LXC}/{name}", ignore_errors=True)
        shutil.rmtree(SOCKETS, ignore_errors=True)

    async def clean(self):
        """Give up on moves whose other side went silent. A guest that has fully arrived is kept, switched off."""
        for token, move in list(self.incoming.items()):
            if not move["active"] and time.monotonic() - move["time"] > 1800:
                if move["ready"]:
                    self._drop(token)
                else:
                    await self.abort(token, move["from"])

    # --- the sending side ---------------------------------------------------
    async def check(self, guest, node, mode):
        """Refuse what cannot work before anything is changed."""
        st, there = self.st, self.st.cluster.status.get(node)
        if node not in st.cluster.others():
            raise ApiError("There is no such server in this cluster.", 404)
        if not there or not there.get("online"):
            raise ApiError(f"{st.cluster.label(node)} is not answering.", 502)
        if guest["id"] == VMID and guest["kind"] == "vm" and st.apps.old.installed():
            raise ApiError("Move the apps in this VM to their own containers first, under App store.")
        if guest.get("pci"):
            raise ApiError("This VM uses a device of this server. Take the device away first.")
        if mode == "live":
            if guest["kind"] != "vm" or guest["status"] != "running":
                raise ApiError("Only a running VM can move while it runs.")
            if await st.vms.snapshots(guest["id"]):
                raise ApiError("A running VM cannot take its snapshots along. Delete them, or choose to shut the VM down for the move.")
            if os.path.exists(guest["disk_path"].replace(".qcow2", "-seed.iso")):
                raise ApiError("This VM can only move while it is off.")
            if guest["cpu_type"] != "portable" and there.get("cpu_id") != st.about()["cpu_id"]:
                raise ApiError("The two servers have different processors. Shut the VM down for the move, or set its processor "
                               "type to Portable under Edit; after that it can move while it runs.")
        elif mode != "off":
            raise ApiError("Unknown way to move.")

    async def send(self, task, guest, node, mode, storage):
        st, number = self.st, guest["id"]
        with st.busy.hold(number, f"moving {guest['name']}"):
            try:
                if mode == "live":
                    await self._send_live(task, guest, node, storage)
                else:
                    await self._send_off(task, guest, node, storage)
            finally:
                await st.refresh()

    async def _begin(self, guest, node, storage, need, **extra):
        return await self.st.cluster.call(node, "POST", "/api/peer/incoming", {
            "kind": guest["kind"], "name": guest["name"], "id": guest["id"], "storage": storage, "need": need,
            "autostart": guest["autostart"], "firewall": self.st.firewall.guest(guest["id"]), **extra}, 60)

    async def _send_off(self, task, guest, node, storage):
        st, number, vm = self.st, guest["id"], guest["kind"] == "vm"
        api, cluster = st.vms if vm else st.containers, st.cluster
        if vm:
            need = os.stat(guest["disk_path"]).st_blocks * 512
        else:  # the archive and its contents
            need = int(int((await run("du", "-sxB1", f"{LXC}/{number}", timeout=600))[1].split()[0]) * 1.6)
        there = await self._begin(guest, node, storage, need)
        base, was_on = f"/api/peer/incoming/{there['move']}", guest["status"] != "stopped"
        work = f"{DATA_DIR}/.outgoing-{there['move']}"
        try:
            if was_on:
                task.say(f"Shutting {guest['name']} down")
                await self._shut_down(api, number)
            task.say(f"Sending it to {cluster.label(node)}")
            if vm:
                os.mkdir(work, 0o700)
                await st.vms.bundle(number, work)
                await self._stream(task, node, f"{base}/data", ["tar", "-C", work, "-chS", "-I", "zstd -1 -T0", "-f", "-", "."])
            else:
                for snapshot in await st.containers.snapshots(number):
                    await self._stream(task, node, f"{base}/snapshots/{snapshot['name']}",
                                       ["cat", f"{SNAPSHOTS}/{number}/{snapshot['name']}.tar.zst"])
                await self._stream(task, node, f"{base}/data", st.containers.pack_command(f"{LXC}/{number}", "-"))
        except BaseException:
            await self._undo(node, base)
            if was_on:
                await api.action(number, "start")
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        # From here on the other server has everything; only now does the guest leave this one.
        await api.delete(number)
        await st.firewall.forget(number)
        await cluster.call(node, "POST", f"{base}/finish", {"start": was_on}, 120)
        self._say_done(task, guest, node, there["id"])

    @staticmethod
    def _say_done(task, guest, node, number):
        task.say(f"Moved. It kept its ID {number}." if number == guest["id"] else f"Moved. Its ID there is {number}, because "
                 f"{guest['id']} was taken.")

    async def _undo(self, node, base):
        try:
            await self.st.cluster.call(node, "DELETE", base, timeout=120)
        except ApiError:
            pass  # it gives up by itself after a while

    @staticmethod
    async def _shut_down(api, number):
        await api.action(number, "shutdown")
        for _ in range(180):
            if next(g for g in await api.list() if g["id"] == number)["status"] == "stopped":
                return
            await asyncio.sleep(1)
        raise ApiError("It did not shut down within three minutes. Shut it down yourself and try again.")

    async def _stream(self, task, node, path, argv):
        """Send the output of a program to another server."""
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, limit=4 * CHUNK)
        errors = asyncio.ensure_future(proc.stderr.read())

        async def body():
            sent, told = 0, 1 << 30
            while data := await proc.stdout.read(CHUNK):
                yield data
                sent += len(data)
                if sent >= told:
                    task.say(f"{sent / (1 << 30):.0f} GB sent")
                    told += 5 << 30
            if await proc.wait():  # breaks the transfer off, so that the other side does not take it for complete
                raise ApiError(f"Reading the guest failed. {(await errors).decode(errors='replace')[-300:]}", 500)

        cluster = self.st.cluster
        url, options = cluster.target(node, path)

        async def transfer():
            async with cluster.http().put(url, data=body(), **options,
                                          timeout=aiohttp.ClientTimeout(total=None, sock_connect=6)) as reply:
                answer = await reply.json()
                if reply.status >= 400:
                    raise ApiError(f"{cluster.label(node)}: {answer.get('error', reply.status)}", 502)

        try:
            await self._unless_gone(node, transfer())
        except (aiohttp.ClientError, ValueError) as err:
            if isinstance(err.__cause__, ApiError):
                raise err.__cause__ from None
            raise ApiError(f"The connection to {cluster.label(node)} was lost.", 502) from None
        finally:
            if proc.returncode is None:
                proc.kill()
                while await proc.stdout.read(CHUNK):  # wait() never returns while there is unread output
                    pass
                await proc.wait()
            errors.cancel()

    async def _unless_gone(self, node, work):
        """Do this, but give up when the other server has been silent for a minute."""
        job, seen = asyncio.ensure_future(work), time.monotonic()
        try:
            while not (await asyncio.wait([job], timeout=3))[0]:
                if self.st.cluster.status.get(node, {}).get("online"):
                    seen = time.monotonic()
                elif time.monotonic() - seen > 60:
                    raise ApiError(f"{self.st.cluster.label(node)} stopped answering.", 502)
            return await job
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    async def _send_live(self, task, guest, node, storage):
        st, cluster, number = self.st, self.st.cluster, guest["id"]
        there = await self._begin(guest, node, storage, guest["disk_used"], live=True, disk_size=guest["disk_size"],
                                  iso=guest["iso"], qemu=await qemu_version())
        token, base, servers = there["move"], f"/api/peer/incoming/{there['move']}", []
        try:
            if not TOKEN_RE.fullmatch(token):
                raise ApiError("The other server's answer was not understood.", 502)
            folder = make_socket_folder(token)
            for which in ("libvirt", "ram", "disk"):
                servers.append(await asyncio.start_unix_server(self._outlet(node, f"{base}/tunnel/{which}"), f"{folder}/{which}",
                                                               limit=4 * CHUNK))
                os.chmod(f"{folder}/{which}", 0o666)
            task.say(f"Copying the disk and memory to {cluster.label(node)} while the VM runs")
            await st.vms.migrate(task, number, there["id"], there["disk"], folder)
        except BaseException:
            await self._undo(node, base)
            raise
        finally:
            for server in servers:
                server.close()
            shutil.rmtree(f"{SOCKETS}/{token}", ignore_errors=True)
        await st.firewall.forget(number)
        await cluster.call(node, "POST", f"{base}/finish", {"start": False}, 60)
        self._say_done(task, guest, node, there["id"])

    def _outlet(self, node, path):
        cluster = self.st.cluster

        async def handle(reader, writer):
            url, options = cluster.target(node, path)
            options.pop("allow_redirects")
            try:
                async with cluster.http().ws_connect(url, max_msg_size=0, compress=0, **options) as ws:
                    await splice(ws, reader, writer)
            except aiohttp.ClientError:
                pass  # libvirt sees its connection end and says so
            finally:
                writer.close()
        return handle
