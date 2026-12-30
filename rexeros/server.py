"""HTTPS server: JSON API, consoles over WebSocket and the dashboard's files."""
import asyncio
import fcntl
import json
import logging
import os
import pty
import shutil
import signal
import ssl
import struct
import termios
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import WSMsgType, web

from .apps import Apps, VMID
from .auth import Auth, COOKIE, LIFETIME, NeedCode, ROLES
from .backups import Backups
from .containers import Containers
from .firewall import Firewall
from .passthrough import Passthrough
from .storage import Storages
from .updates import Updates
from .system import System
from .util import ApiError, Busy, CONF_DIR, DATA_DIR, Tasks, check_iso, check_name, run
from .vms import IMAGES, ISOS, VMs, parse_create

LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger("rexeros")
routes = web.RouteTableDef()

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# Reading needs the viewer role and every change needs admin, except for what is listed here.
ACCESS = {
    ("POST", "/api/logout"): "viewer",
    ("POST", "/api/account/password"): "viewer",
    ("POST", "/api/account/totp"): "viewer",
    ("POST", "/api/{kind}/{id}/action"): "operator",
    ("POST", "/api/{kind}/{id}/snapshots"): "operator",
    ("POST", "/api/{kind}/{id}/backup"): "operator",
    ("POST", "/api/apps/{name}/action"): "operator",
    ("GET", "/api/apps/{name}/logs"): "operator",
    ("GET", "/api/ws/vnc/{id}"): "operator",
    ("GET", "/api/ws/container/{id}"): "operator",
    ("GET", "/api/ws/shell"): "admin",
    ("GET", "/api/users"): "admin",
    ("GET", "/api/disks"): "admin",
}


def needed_role(method, path):
    return ACCESS.get((method, path)) or ("viewer" if method in ("GET", "HEAD") else "admin")


class State:
    def __init__(self, vms, containers, system, apps, auth, tasks, storages=None, firewall=None, backups_file=None,
                 updates=None, passthrough=None):
        self.reserved = set()
        self.updates, self.passthrough = updates, passthrough
        self.busy = Busy()
        self.consoles = set()
        self.storages, self.firewall = storages, firewall
        self.backups = backups_file and Backups(storages, vms, containers, self.busy, tasks, self.next_id,
                                                self.reserved_free, backups_file)
        self.vms, self.containers, self.system = vms, containers, system
        self.apps, self.auth, self.tasks = apps, auth, tasks
        self.guests = []
        self.guest_error = None
        self._refreshing = None

    def reserved_free(self, number):
        self.reserved.discard(number)

    async def close_consoles(self):
        """End consoles whose user has signed out, was removed or got another role."""
        for ws, token in list(self.consoles):
            if not self.auth.user(token):
                await ws.close(message=b"Signed out")

    async def settle(self):
        """Refresh after a change, but do not hold up the reply while a VM is busy."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.ensure_future(self.refresh())
        await asyncio.wait([self._refreshing], timeout=1.5)

    async def refresh(self):
        self.system.sample_cpu()
        self.guest_error = None
        try:
            vms = await self.vms.list()
        except ApiError as err:
            vms, self.guest_error = [], err.message
        self.guests = sorted(vms + await self.containers.list(), key=lambda g: g["id"])
        if self.firewall and not self.guest_error:
            await self.firewall.sync(self.guests)

    async def next_id(self):
        """Hold the next free ID until the guest using it exists."""
        used = {g["id"] for g in await self.vms.list()} | set(self.containers.ids())
        used |= self.reserved | {VMID}
        if self.backups:  # so that a restore can never land on an unrelated guest
            used |= {b["guest"] for b in self.backups.list()}
        number = 100
        while number in used:
            number += 1
        self.reserved.add(number)
        return number


STATE = web.AppKey("state", State)


def state(request):
    return request.app[STATE]


async def body_of(request):
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError("The request was not valid JSON.") from None
    if not isinstance(data, dict):
        raise ApiError("The request must be a JSON object.")
    return data


def same_origin(request):
    origin = request.headers.get("Origin")
    return bool(origin) and urlsplit(origin).netloc == request.host


@web.middleware
async def guard(request, handler):
    try:
        if request.path.startswith("/api/"):
            if request.method not in ("GET", "HEAD") and request.headers.get("X-RexerOS") != "1":
                raise ApiError("The request did not come from the dashboard.", 403)
            if request.path != "/api/login":
                auth = state(request).auth
                user = request["user"] = auth.user(request.cookies.get(COOKIE))
                if not user:
                    raise ApiError("Sign in to continue.", 401)
                resource = request.match_info.route.resource
                need = needed_role(request.method, resource.canonical if resource else "")
                if ROLES.index(auth.role(user)) < ROLES.index(need):
                    raise ApiError("Your role does not allow this.", 403)
                if request.method not in ("GET", "HEAD") or request.path.startswith("/api/ws/"):
                    log.info("%s: %s %s", user, request.method, request.path)  # an audit trail in the journal
            if request.path.startswith("/api/ws/") and not same_origin(request):
                raise ApiError("The request did not come from the dashboard.", 403)
        response = await handler(request)
    except ApiError as err:
        response = web.json_response({"error": err.message, "need_code": isinstance(err, NeedCode)},
                                     status=err.status)
    except web.HTTPException as err:
        if err.status < 400:
            raise
        response = web.json_response({"error": err.reason}, status=err.status)
    except (asyncio.CancelledError, ConnectionResetError):
        raise
    except Exception:
        log.exception("%s %s failed", request.method, request.path)
        response = web.json_response({"error": "Something went wrong. See journalctl -u rexeros."}, status=500)
    if not response.prepared:
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store" if request.path.startswith("/api/") else "no-cache"
    return response


def done(**extra):
    return web.json_response({"ok": True, **extra})


# --- session -------------------------------------------------------------
@routes.post("/api/login")
async def login(request):
    body = await body_of(request)
    token = await state(request).auth.login(body.get("user"), body.get("password"), request.remote,
                                            body.get("code"))
    response = done(user=body["user"])
    response.set_cookie(COOKIE, token, max_age=LIFETIME, httponly=True, secure=True, samesite="Strict", path="/")
    return response


@routes.post("/api/logout")
async def logout(request):
    state(request).auth.logout(request.cookies.get(COOKIE))
    response = done()
    response.del_cookie(COOKIE, path="/")
    return response


@routes.post("/api/account/password")
async def own_password(request):
    body = await body_of(request)
    await state(request).auth.own_password(request["user"], body.get("old"), body.get("new"),
                                           request.cookies.get(COOKIE))
    return done()


@routes.post("/api/account/totp")
async def own_totp(request):
    body, auth, user = await body_of(request), state(request).auth, request["user"]
    if body.get("step") == "start":
        import qrcode
        secret = auth.totp_start(user)
        code = qrcode.QRCode(border=0)
        label = quote(f"RexerOS:{user}@{os.uname().nodename}")
        code.add_data(f"otpauth://totp/{label}?secret={secret}&issuer=RexerOS")
        code.make()
        return done(secret=secret, qr=["".join("1" if c else "0" for c in row) for row in code.get_matrix()])
    if body.get("step") == "confirm":
        return done(recovery=auth.totp_confirm(user, body.get("code")))
    if body.get("step") == "disable":
        auth.totp_disable(user, body.get("code"))
        return done()
    raise ApiError("Unknown step.")


@routes.get("/api/users")
async def users_list(request):
    return web.json_response(state(request).auth.public())


@routes.post("/api/users")
async def users_add(request):
    body = await body_of(request)
    await state(request).auth.add(body.get("name"), body.get("password"), body.get("role"))
    return done()


@routes.patch("/api/users/{name}")
async def users_change(request):
    await state(request).auth.change(request.match_info["name"], await body_of(request))
    return done()


@routes.delete("/api/users/{name}")
async def users_remove(request):
    state(request).auth.remove(request.match_info["name"])
    return done()


# --- overview ------------------------------------------------------------
@routes.get("/api/overview")
async def overview(request):
    st = state(request)
    return web.json_response({
        "user": request["user"], "role": st.auth.role(request["user"]),
        "totp": next(u["totp"] for u in st.auth.public() if u["name"] == request["user"]),
        "storages": st.storages.names() if st.storages else ["local"], "node": st.system.info(),
        "updates": st.updates.waiting() if st.updates else None,
        "guests": st.guests, "guest_error": st.guest_error, "tasks": st.tasks.public()})


@routes.get("/api/network")
async def network(request):
    return web.json_response(await state(request).system.network())


@routes.post("/api/power")
async def power(request):
    action = (await body_of(request)).get("action")
    if action not in ("reboot", "poweroff"):
        raise ApiError("Unknown action.")
    await run("systemctl", "--no-block", action)
    return done()


# --- updates and devices ----------------------------------------------------
@routes.get("/api/system")
async def system_state(request):
    st = state(request)
    admin = st.auth.role(request["user"]) == "admin"
    updates, devices = await asyncio.gather(st.updates.status(admin), st.passthrough.overview(st.guests))
    return web.json_response({"updates": updates, "passthrough": devices})


def nothing_running(st):
    """An update restarts this service, which would break off long jobs."""
    jobs = [t.title for t in st.tasks.items if t.state == "running"] + list(st.busy.jobs.values())
    if jobs:
        raise ApiError(f"Wait until this is finished: {jobs[0]}.", 409)


@routes.post("/api/updates/check")
async def updates_check(request):
    await state(request).updates.check()
    return done()


@routes.put("/api/updates/settings")
async def updates_settings(request):
    body, updates = await body_of(request), state(request).updates
    if "token" in body:
        updates.set_token(body["token"])
    if "auto" in body:
        updates.set_auto(body["auto"])
    return done()


@routes.put("/api/updates/file")
async def updates_file(request):
    return done(version=await state(request).updates.receive(request.content.iter_chunked(1 << 20)))


@routes.post("/api/updates/install")
async def updates_install(request):
    st, what = state(request), (await body_of(request)).get("what")
    nothing_running(st)
    if what == "packages":
        await st.updates.install_packages()
    elif what == "file":
        await st.updates.install()
    elif what == "latest":
        await st.updates.download()
        nothing_running(st)
        await st.updates.install()
    else:
        raise ApiError("Unknown update.")
    return done()


@routes.post("/api/passthrough/iommu")
async def iommu_on(request):
    st = state(request)
    return done(task=st.tasks.start("Turn on the IOMMU", st.passthrough.enable_iommu).id)


@routes.put("/api/passthrough/{address}")
async def device_reserve(request):
    st, reserve = state(request), bool((await body_of(request)).get("reserve"))

    async def job(task):
        with st.busy.hold("devices", "preparing devices"):
            await st.passthrough.change(task, request.match_info["address"], reserve, await st.vms.list())

    st.busy.check("devices")
    title = "Reserve a device for VMs" if reserve else "Give a device back to the server"
    return done(task=st.tasks.start(title, job).id)


# --- guests --------------------------------------------------------------
@routes.post("/api/vms")
async def vm_create(request):
    st = state(request)
    spec = parse_create(await body_of(request))
    vmid = await st.next_id()
    try:
        await st.vms.create(vmid, spec)
    finally:
        st.reserved.discard(vmid)
    await st.settle()
    return done(id=vmid)


@routes.post("/api/containers")
async def ct_create(request):
    st = state(request)
    spec = st.containers.parse_create(await body_of(request))
    ctid = await st.next_id()

    async def job(task):
        try:
            await st.containers.create(task, ctid, spec)
        finally:
            st.reserved.discard(ctid)
            await st.refresh()

    task = st.tasks.start(f"Create container {spec['name']}", job)
    return done(id=ctid, task=task.id)


@routes.get("/api/containers/images")
async def ct_images(request):
    return web.json_response(await state(request).containers.images())


def guest_api(request):
    st = state(request)
    return (st.vms if request.match_info["kind"] == "vms" else st.containers), int(request.match_info["id"])


GUEST = r"/api/{kind:vms|containers}/{id:\d{1,9}}"


@routes.post(GUEST + "/action")
async def guest_action(request):
    api, number = guest_api(request)
    state(request).busy.check(number)
    await api.action(number, (await body_of(request)).get("action"))
    await state(request).settle()
    return done()


@routes.patch(GUEST)
async def guest_update(request):
    api, number = guest_api(request)
    state(request).busy.check(number)
    body = await body_of(request)
    if "pci" in body:
        if request.match_info["kind"] != "vms":
            raise ApiError("Only VMs can be given devices.")
        st = state(request)
        body["pci"] = await st.passthrough.for_vm(number, body["pci"], await st.vms.list())
    await api.update(number, body)
    await state(request).settle()
    return done()


@routes.delete(GUEST)
async def guest_delete(request):
    api, number = guest_api(request)
    if number == VMID and state(request).apps.installed():
        raise ApiError("Remove the installed apps before deleting the apps VM.")
    with state(request).busy.hold(number, "deleting it"):
        await api.delete(number)
    await state(request).firewall.forget(number)
    await state(request).settle()
    return done()


# --- snapshots, backups and firewall of one guest --------------------------
@routes.get(GUEST + "/snapshots")
async def snapshots_list(request):
    api, number = guest_api(request)
    return web.json_response(await api.snapshots(number))


@routes.post(GUEST + "/snapshots")
async def snapshots_create(request):
    api, number = guest_api(request)
    st, name = state(request), check_name((await body_of(request)).get("name"))

    async def job(_task):
        with st.busy.hold(number, "taking a snapshot"):
            await api.snapshot_create(number, name)

    st.busy.check(number)
    return done(task=st.tasks.start(f"Snapshot {name} of {number}", job).id)


@routes.post(GUEST + "/snapshots/{name}/restore")
async def snapshots_restore(request):
    api, number = guest_api(request)
    st, name = state(request), check_name(request.match_info["name"])

    async def job(_task):
        with st.busy.hold(number, "going back to a snapshot"):
            await api.snapshot_restore(number, name)

    st.busy.check(number)
    return done(task=st.tasks.start(f"Restore snapshot {name} of {number}", job).id)


@routes.delete(GUEST + "/snapshots/{name}")
async def snapshots_delete(request):
    api, number = guest_api(request)
    with state(request).busy.hold(number, "deleting a snapshot"):
        await api.snapshot_delete(number, check_name(request.match_info["name"]))
    return done()


@routes.post(GUEST + "/backup")
async def backup_now(request):
    _, number = guest_api(request)
    st, storage = state(request), str((await body_of(request)).get("storage") or "local")
    st.busy.check(number)
    if storage not in st.storages.names():
        raise ApiError("There is no such storage.")
    return done(task=st.tasks.start(f"Backup of {number}", st.backups.create, number, storage).id)


@routes.get(GUEST + "/firewall")
async def guest_firewall(request):
    return web.json_response(state(request).firewall.guest(guest_api(request)[1]))


@routes.put(GUEST + "/firewall")
async def guest_firewall_set(request):
    st, (_, number) = state(request), guest_api(request)
    if number not in [g["id"] for g in st.guests]:
        raise ApiError("There is no such guest.", 404)
    await st.firewall.set_guest(number, await body_of(request))
    return done()


@routes.get("/api/firewall")
async def server_firewall(request):
    return web.json_response({**state(request).firewall.data["server"], "you": request.remote})


@routes.put("/api/firewall")
async def server_firewall_set(request):
    await state(request).firewall.set_server(await body_of(request), request.remote)
    return done()


# --- backups ---------------------------------------------------------------
@routes.get("/api/backups")
async def backups_list(request):
    st = state(request)
    return web.json_response({"backups": await asyncio.to_thread(st.backups.list), "jobs": st.backups.jobs})


@routes.post("/api/backups/restore")
async def backups_restore(request):
    st = state(request)
    args = st.backups.check_restore(await body_of(request))
    return done(task=st.tasks.start(f"Restore {args[1]['guest_name']}", st.backups.restore, *args).id)


@routes.delete("/api/backups/{storage}/{name}")
async def backups_delete(request):
    await state(request).backups.delete(request.match_info["storage"], request.match_info["name"])
    return done()


@routes.post("/api/backup-jobs")
async def jobs_add(request):
    state(request).backups.add_job(await body_of(request))
    return done()


@routes.patch("/api/backup-jobs/{job}")
async def jobs_change(request):
    state(request).backups.change_job(request.match_info["job"], await body_of(request))
    return done()


@routes.delete("/api/backup-jobs/{job}")
async def jobs_remove(request):
    state(request).backups.remove_job(request.match_info["job"])
    return done()


@routes.post("/api/backup-jobs/{job}/run")
async def jobs_run(request):
    return done(task=state(request).backups.start_job(request.match_info["job"]).id)


# --- ZFS pools ---------------------------------------------------------------
@routes.get("/api/disks")
async def disks(request):
    return web.json_response(await state(request).storages.disks())


@routes.post("/api/pools")
async def pool_create(request):
    await state(request).storages.create_pool(await body_of(request))
    return done()


@routes.post("/api/pools/{name}/scrub")
async def pool_scrub(request):
    await state(request).storages.scrub(request.match_info["name"])
    return done()


@routes.delete("/api/pools/{name}")
async def pool_destroy(request):
    st, name = state(request), request.match_info["name"]
    if [j for j in st.backups.jobs if j["storage"] == name]:
        raise ApiError("A backup schedule uses this pool. Change that first.")
    await st.storages.destroy_pool(name)
    return done()


# --- storage -------------------------------------------------------------
@routes.get("/api/storage")
async def storage(request):
    pools = await state(request).storages.list()

    def look():
        isos = []
        for name in sorted(os.listdir(ISOS)):
            path = f"{ISOS}/{name}"
            if os.path.isfile(path) and not name.endswith(".part"):
                isos.append({"name": name, "size": os.path.getsize(path)})
        images = []
        for pool in pools:
            try:
                folder = state(request).storages.folder(pool["name"], "images")
            except ApiError:
                continue
            images += [{"name": n, "storage": pool["name"], "used": os.stat(f"{folder}/{n}").st_blocks * 512}
                       for n in sorted(os.listdir(folder)) if n.endswith(".qcow2")]
        return {"pools": pools, "isos": isos, "disks": images}
    return web.json_response(await asyncio.to_thread(look))


async def save_iso(name, chunks, size, task=None):
    path = f"{ISOS}/{name}"
    part = f"{path}.part"
    if os.path.exists(path):
        raise ApiError("An image with that name already exists.")
    if size and size > shutil.disk_usage(ISOS).free - (1 << 30):
        raise ApiError("There is not enough free space for this image.", 507)
    try:
        handle = open(part, "xb")
    except FileExistsError:
        raise ApiError("That image is already being added.", 409) from None
    try:
        total = 0
        with handle:
            async for chunk in chunks:
                await asyncio.to_thread(handle.write, chunk)
                total += len(chunk)
                if task and size:
                    task.progress = round(100 * total / size)
        if size and total != size:
            raise ApiError("The transfer stopped before the whole file arrived.")
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.unlink(part)


@routes.put("/api/isos/{name}")
async def iso_upload(request):
    name = check_iso(request.match_info["name"])
    await save_iso(name, request.content.iter_chunked(1 << 20), request.content_length)
    return done()


@routes.post("/api/isos")
async def iso_download(request):
    body = await body_of(request)
    url = str(body.get("url", ""))
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ApiError("Enter a full http or https address.")
    name = check_iso(body.get("name") or os.path.basename(parts.path))

    async def job(task):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=60)) as http:
                async with http.get(url) as reply:
                    reply.raise_for_status()
                    await save_iso(name, reply.content.iter_chunked(1 << 20), reply.content_length, task)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise ApiError(f"The download failed: {err}") from None

    return done(task=state(request).tasks.start(f"Download {name}", job).id)


@routes.delete("/api/isos/{name}")
async def iso_delete(request):
    name = check_iso(request.match_info["name"])
    users = [v["name"] for v in await state(request).vms.list() if v["iso"] == name]
    if users:
        raise ApiError(f"Eject this image from {', '.join(users)} first.")
    if not os.path.isfile(f"{ISOS}/{name}"):
        raise ApiError("That image does not exist.", 404)
    os.unlink(f"{ISOS}/{name}")
    return done()


# --- app store -----------------------------------------------------------
@routes.get("/api/apps")
async def apps_list(request):
    st = state(request)
    return web.json_response(await st.apps.overview(st.auth.role(request["user"]) == "admin"))


@routes.post("/api/apps/setup")
async def apps_setup(request):
    st = state(request)
    spec = st.apps.parse_setup(await body_of(request))
    if st.apps.busy or await st.apps.vm():
        raise ApiError("The apps VM already exists or is being set up.", 409)
    st.apps.busy = True
    return done(task=st.tasks.start("Set up app store", st.apps.setup, spec).id)


@routes.post("/api/apps/custom")
async def apps_custom(request):
    st = state(request)
    app, env = st.apps.prepare_custom(await body_of(request))
    return done(task=st.tasks.start(f"Install {app['name']}", st.apps.deploy, app, env).id)


@routes.post("/api/apps/{name}/deploy")
async def apps_deploy(request):
    st = state(request)
    app, env = st.apps.prepare(request.match_info["name"], await body_of(request))
    return done(task=st.tasks.start(f"Install {app['name']}", st.apps.deploy, app, env).id)


@routes.post("/api/apps/{name}/action")
async def apps_action(request):
    st, name = state(request), request.match_info["name"]
    action = str((await body_of(request)).get("action"))
    if name not in st.apps.installed():
        raise ApiError("That app is not installed.", 404)
    return done(task=st.tasks.start(f"{action.capitalize()} {name}", st.apps.action, name, action).id)


@routes.get("/api/apps/{name}/logs")
async def apps_logs(request):
    return web.json_response({"text": await state(request).apps.logs(request.match_info["name"])})


@routes.delete("/api/apps/{name}")
async def apps_remove(request):
    st, name = state(request), request.match_info["name"]
    if name not in st.apps.installed():
        raise ApiError("That app is not installed.", 404)
    wipe = request.query.get("data") == "delete"
    return done(task=st.tasks.start(f"Remove {name}", st.apps.remove, name, wipe).id)


# --- consoles ------------------------------------------------------------
@routes.get(r"/api/ws/vnc/{id:\d{1,9}}")
async def vnc(request):
    path = await state(request).vms.vnc_socket(int(request.match_info["id"]))
    reader, writer = await asyncio.open_unix_connection(path)
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 24)
    try:
        await ws.prepare(request)
        entry = (ws, request.cookies.get(COOKIE))
        state(request).consoles.add(entry)

        async def outward():
            while data := await reader.read(65536):
                await ws.send_bytes(data)
            await ws.close()

        pump = asyncio.ensure_future(outward())
        try:
            async for message in ws:
                if message.type == WSMsgType.BINARY:
                    writer.write(message.data)
                    await writer.drain()
        finally:
            state(request).consoles.discard(entry)
            pump.cancel()
    finally:
        writer.close()
    return ws


async def terminal(request, argv):
    """Attach a program on a pseudo-terminal to a WebSocket."""
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    entry = (ws, request.cookies.get(COOKIE))
    state(request).consoles.add(entry)
    main, child = pty.openpty()
    env = {"TERM": "xterm-256color", "HOME": "/root", "LANG": "C.UTF-8",
           "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=child, stdout=child, stderr=child, env=env, cwd="/root", start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
    os.close(child)
    os.set_blocking(main, False)
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()

    def readable():
        try:
            data = os.read(main, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(main)
        queue.put_nowait(data)

    loop.add_reader(main, readable)

    async def outward():
        while data := await queue.get():
            await ws.send_bytes(data)
        await ws.close()

    pump = asyncio.ensure_future(outward())
    try:
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                view = message.data
                while view:
                    try:
                        view = view[os.write(main, view):]
                    except BlockingIOError:
                        await asyncio.sleep(0.01)
            elif message.type == WSMsgType.TEXT:
                size = json.loads(message.data)
                rows, cols = (max(1, min(500, int(size[k]))) for k in ("rows", "cols"))
                fcntl.ioctl(main, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except (OSError, ValueError, KeyError, TypeError):
        pass  # the program ended, or the browser sent nonsense
    finally:
        state(request).consoles.discard(entry)
        pump.cancel()
        loop.remove_reader(main)
        os.close(main)
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
    return ws


@routes.get(r"/api/ws/container/{id:\d{1,9}}")
async def ct_console(request):
    argv = await state(request).containers.shell_command(int(request.match_info["id"]))
    return await terminal(request, argv)


@routes.get("/api/ws/shell")
async def host_shell(request):
    return await terminal(request, ["/bin/bash", "-l"])


# --- startup -------------------------------------------------------------
@routes.get("/")
async def index(_request):
    return web.FileResponse(f"{LIB}/web/index.html")


async def sampler(app):
    async def refresh():
        try:
            await app[STATE].refresh()
        except Exception:
            log.exception("Could not refresh the guest list")

    async def loop():
        looking = None
        while True:
            await asyncio.sleep(3)
            await refresh()
            await st.close_consoles()
            try:
                st.backups.tick()
            except Exception:
                log.exception("Could not check the backup schedules")
            if looking is None or looking.done():
                looking = asyncio.ensure_future(st.updates.tick())

    st = app[STATE]
    try:
        await st.vms.fix_names()
        st.containers.fix_names()
        await st.storages.prepare()
        st.backups.clean()
    except Exception:
        log.exception("Could not finish the startup checks")
    await refresh()
    job = asyncio.create_task(loop())
    yield
    job.cancel()


def make_app(st, background=True):
    app = web.Application(middlewares=[guard], client_max_size=1 << 20)
    app[STATE] = st
    app.add_routes(routes)
    app.router.add_static("/static", f"{LIB}/web")
    for url, folder in (("/novnc", "/usr/share/novnc"), ("/xterm", "/usr/share/nodejs/xterm"),
                        ("/xterm-fit", "/usr/share/nodejs/xterm-addon-fit")):
        if os.path.isdir(folder):
            app.router.add_static(url, folder, follow_symlinks=True)
    if background:
        app.cleanup_ctx.append(sampler)
    return app


async def make_certificate():
    cert, key = f"{CONF_DIR}/tls/cert.pem", f"{CONF_DIR}/tls/key.pem"
    if not os.path.exists(cert):
        os.makedirs(os.path.dirname(cert), mode=0o700, exist_ok=True)
        host = os.uname().nodename
        await run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                  "-nodes", "-days", "3650", "-subj", f"/O=RexerOS/CN={host}",
                  "-addext", f"subjectAltName=DNS:{host}", "-keyout", key, "-out", cert)
    return cert, key


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for folder in (IMAGES, ISOS):
        os.makedirs(folder, mode=0o711, exist_ok=True)
    os.makedirs("/run/rexeros", mode=0o700, exist_ok=True)
    for name in os.listdir(ISOS):  # left over from interrupted transfers
        if name.endswith(".part"):
            os.unlink(f"{ISOS}/{name}")
    with open(f"{LIB}/VERSION", encoding="ascii") as handle:
        version = handle.read().strip()
    cert, key = asyncio.run(make_certificate())
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    storages = Storages()
    vms = VMs(storages)
    st = State(vms, Containers(), System(version), Apps(vms, f"{LIB}/catalog"), Auth(), Tasks(),
               storages, Firewall(), f"{DATA_DIR}/backup-jobs.json", Updates(version), Passthrough())
    web.run_app(make_app(st), port=8006, ssl_context=context, access_log=None, print=None,
                shutdown_timeout=3)


if __name__ == "__main__":
    main()
