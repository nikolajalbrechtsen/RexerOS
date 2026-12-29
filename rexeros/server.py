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
from urllib.parse import urlsplit

import aiohttp
from aiohttp import WSMsgType, web

from .apps import Apps, VMID
from .auth import Auth, COOKIE, LIFETIME
from .containers import Containers
from .system import System
from .util import ApiError, CONF_DIR, DATA_DIR, Tasks, check_iso, run
from .vms import IMAGES, ISOS, VMs, parse_create

LIB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger("rexeros")
routes = web.RouteTableDef()

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class State:
    def __init__(self, vms, containers, system, apps, auth, tasks):
        self.vms, self.containers, self.system = vms, containers, system
        self.apps, self.auth, self.tasks = apps, auth, tasks
        self.guests = []
        self.guest_error = None
        self.reserved = set()
        self._refreshing = None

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

    async def next_id(self):
        """Hold the next free ID until the guest using it exists."""
        used = {g["id"] for g in await self.vms.list()} | set(self.containers.ids())
        used |= self.reserved | {VMID}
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
            if request.path != "/api/login" and not state(request).auth.user(request.cookies.get(COOKIE)):
                raise ApiError("Sign in to continue.", 401)
            if request.path.startswith("/api/ws/") and not same_origin(request):
                raise ApiError("The request did not come from the dashboard.", 403)
        response = await handler(request)
    except ApiError as err:
        response = web.json_response({"error": err.message}, status=err.status)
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
    token = await state(request).auth.login(body.get("user"), body.get("password"), request.remote)
    response = done(user=body["user"])
    response.set_cookie(COOKIE, token, max_age=LIFETIME, httponly=True, secure=True, samesite="Strict", path="/")
    return response


@routes.post("/api/logout")
async def logout(request):
    state(request).auth.logout(request.cookies.get(COOKIE))
    response = done()
    response.del_cookie(COOKIE, path="/")
    return response


# --- overview ------------------------------------------------------------
@routes.get("/api/overview")
async def overview(request):
    st = state(request)
    return web.json_response({
        "user": st.auth.user(request.cookies.get(COOKIE)), "node": st.system.info(),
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
    await api.action(number, (await body_of(request)).get("action"))
    await state(request).settle()
    return done()


@routes.patch(GUEST)
async def guest_update(request):
    api, number = guest_api(request)
    await api.update(number, await body_of(request))
    await state(request).settle()
    return done()


@routes.delete(GUEST)
async def guest_delete(request):
    api, number = guest_api(request)
    if number == VMID and state(request).apps.installed():
        raise ApiError("Remove the installed apps before deleting the apps VM.")
    await api.delete(number)
    await state(request).settle()
    return done()


# --- storage -------------------------------------------------------------
@routes.get("/api/storage")
async def storage(request):
    def look():
        isos = []
        for name in sorted(os.listdir(ISOS)):
            path = f"{ISOS}/{name}"
            if os.path.isfile(path) and not name.endswith(".part"):
                isos.append({"name": name, "size": os.path.getsize(path)})
        disks = [{"name": n, "used": os.stat(f"{IMAGES}/{n}").st_blocks * 512}
                 for n in sorted(os.listdir(IMAGES)) if n.endswith(".qcow2")]
        usage = shutil.disk_usage(DATA_DIR)
        return {"path": DATA_DIR, "total": usage.used + usage.free, "used": usage.used,
                "isos": isos, "disks": disks}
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
    return web.json_response(await state(request).apps.overview())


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
            pump.cancel()
    finally:
        writer.close()
    return ws


async def terminal(request, argv):
    """Attach a program on a pseudo-terminal to a WebSocket."""
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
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
        while True:
            await asyncio.sleep(3)
            await refresh()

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
    vms = VMs()
    st = State(vms, Containers(), System(version), Apps(vms, f"{LIB}/catalog"), Auth(), Tasks())
    web.run_app(make_app(st), port=8006, ssl_context=context, access_log=None, print=None,
                shutdown_timeout=3)


if __name__ == "__main__":
    main()
