#!/usr/bin/env python3
"""Exercise a running RexerOS server through its API.

    REXEROS_PASSWORD=... tools/smoke.py https://192.168.1.50:8006 [vm] [container] [apps] [catalog]

Everything it creates is removed again, except the app store VM.
"""
import asyncio
import json
import os
import sys
import time

import aiohttp

URL = sys.argv[1].rstrip("/")
PARTS = sys.argv[2:] or ["vm", "container"]
ALPINE = "https://dl-cdn.alpinelinux.org/alpine/v3.22/releases/x86_64/alpine-virt-3.22.0-x86_64.iso"
START = time.monotonic()


def ok(text):
    print(f"[{time.monotonic() - START:5.1f}s] ok  {text}", flush=True)


class Client:
    def __init__(self, http):
        self.http = http

    async def call(self, method, path, body=None, expect=200):
        begun = time.monotonic()
        async with self.http.request(method, f"{URL}/api{path}", json=body, headers={"X-RexerOS": "1"}) as reply:
            data = await reply.json()
            if time.monotonic() - begun > 3:
                print(f"         slow: {method} {path} {time.monotonic() - begun:.1f}s", flush=True)
            assert reply.status == expect, f"{method} {path}: {reply.status} {data}"
            return data

    async def task(self, number, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            task = next(t for t in (await self.call("GET", "/overview"))["tasks"] if t["id"] == number)
            if task["state"] != "running":
                assert task["state"] == "ok", f"{task['title']}: {task['log']}"
                return task
            await asyncio.sleep(1)
        raise AssertionError(f"{task['title']} took more than {limit}s: {task['log'][-3:]}")

    async def guest(self, number, check, limit, what):
        end, found = time.monotonic() + limit, None
        while time.monotonic() < end:
            found = next((g for g in (await self.call("GET", "/overview"))["guests"] if g["id"] == number), None)
            if check(found):
                return found
            await asyncio.sleep(1)
        raise AssertionError(f"guest {number}: {what} did not happen within {limit}s: {found}")

    def ws(self, path):
        return self.http.ws_connect(f"{URL}/api/ws/{path}", origin=URL)


async def read_until(ws, want, limit=20):
    data = b""
    async with asyncio.timeout(limit):
        async for message in ws:
            data += message.data if isinstance(message.data, bytes) else b""
            if want in data:
                return data
    raise AssertionError(f"{want!r} not seen in {data[-300:]!r}")


async def test_vm(c):
    name = "smoke-alpine.iso"
    if name not in [i["name"] for i in (await c.call("GET", "/storage"))["isos"]]:
        await c.task((await c.call("POST", "/isos", {"url": ALPINE, "name": name}))["task"], 120)
    ok("downloaded an ISO")
    made = []
    for os_type, firmware in (("linux", "bios"), ("windows", "uefi")):
        made.append((await c.call("POST", "/vms", {"name": f"smoke-{os_type}", "os": os_type, "firmware": firmware,
                                                    "cores": 1, "memory": 512, "disk": 4, "iso": name}))["id"])
    ok("created a Linux/BIOS VM and a Windows/UEFI/TPM VM")
    for vmid in made:
        await c.guest(vmid, lambda g: g and g["status"] == "running", 20, "running")
        async with c.ws(f"vnc/{vmid}") as ws:
            await read_until(ws, b"RFB 003.008")
    ok("both run and their consoles answer")
    await c.call("DELETE", f"/isos/{name}", expect=400)
    await c.call("PATCH", f"/vms/{made[0]}", {"cores": 2}, expect=400)
    for vmid in made:
        await c.call("PATCH", f"/vms/{vmid}", {"iso": "", "autostart": True})
        found = await c.guest(vmid, lambda g: g["iso"] is None, 15, "eject")
        assert found["autostart"]
        await c.call("POST", f"/vms/{vmid}/action", {"action": "stop"})
        await c.call("PATCH", f"/vms/{vmid}", {"cores": 2, "memory": 640, "name": "smoke-renamed"})
        found = await c.guest(vmid, lambda g: g["name"] == "smoke-renamed", 15, "rename")
        assert found["cores"] == 2 and found["memory"] == 640 << 20
        await c.call("DELETE", f"/vms/{vmid}")
    await c.call("DELETE", f"/isos/{name}")
    left = await c.call("GET", "/storage")
    assert not [d for d in left["disks"] if d["name"].split(".")[0] in map(str, made)]
    ok("ejected, stopped, edited and deleted both")


async def test_container(c):
    images = await c.call("GET", "/containers/images")
    distro = "alpine"
    made = await c.call("POST", "/containers", {"name": "smoke-ct", "distro": distro, "release": images[distro][0],
                                                 "memory": 256, "autostart": True})
    await c.task(made["task"], 180)
    ctid = made["id"]
    found = await c.guest(ctid, lambda g: g and g["status"] == "running" and g["ip"], 40, "network address")
    ok(f"container {distro} {images[distro][0]} has address {found['ip']}")
    async with c.ws(f"container/{ctid}") as ws:
        await ws.send_str(json.dumps({"rows": 24, "cols": 80}))
        await read_until(ws, b"# ")
        await ws.send_bytes(b"echo up-$((40+2)); cat /proc/self/uid_map; hostname\n")
        out = await read_until(ws, b"smoke-ct\r")
        assert b"up-42" in out and b"100000" in out, out
    ok("its console works and it is unprivileged")
    await c.call("PATCH", f"/containers/{ctid}", {"memory": 384, "cores": 2, "name": "smoke-two"})
    await c.call("POST", f"/containers/{ctid}/action", {"action": "reboot"})
    found = await c.guest(ctid, lambda g: g["status"] == "running" and g["name"] == "smoke-two", 30, "restart")
    assert found["memory"] == 384 << 20 and found["cores"] == 2 and found["autostart"]
    await c.call("DELETE", f"/containers/{ctid}", expect=400)
    await c.call("POST", f"/containers/{ctid}/action", {"action": "shutdown"})
    await c.guest(ctid, lambda g: g["status"] == "stopped", 30, "shutdown")
    await c.call("DELETE", f"/containers/{ctid}")
    await c.guest(ctid, lambda g: g is None, 10, "delete")
    ok("edited, restarted, shut down and deleted it")


async def test_apps(c):
    state = await c.call("GET", "/apps")
    if not state["vm"]:
        made = await c.call("POST", "/apps/setup", {"cores": 2, "memory": int(os.environ.get("APPS_MEMORY", 1024)), "disk": 20})
        await c.task(made["task"], 1500)
    ok("the apps VM runs Docker")
    for name, port in (("uptime-kuma", 3001), ("vaultwarden", 8443)):
        await c.task((await c.call("POST", f"/apps/{name}/deploy", {"settings": {"WEB_PORT": port}}))["task"], 600)
        app = next(a for a in (await c.call("GET", "/apps"))["installed"] if a["id"] == name)
        assert app["state"] == "running" and app["url"].endswith(f":{port}"), app
        ok(f"installed {name}: {app['url']}")
    for _ in range(30):
        text = (await c.call("GET", "/apps/vaultwarden/logs"))["text"]
        if "Rocket has launched" in text:
            break
        await asyncio.sleep(1)
    assert "Rocket has launched" in text and "\x1b" not in text, text[-500:]
    for action in ("stop", "start"):
        await c.task((await c.call("POST", "/apps/vaultwarden/action", {"action": action}))["task"], 120)
    await c.task((await c.call("DELETE", "/apps/vaultwarden?data=delete"))["task"], 120)
    assert [a["id"] for a in (await c.call("GET", "/apps"))["installed"]] == ["uptime-kuma"]
    ok("read logs, stopped, started and removed an app")


async def test_catalog(c):
    """Install every app, or those in ONLY=a,b, open its page, and remove it.

    Must run where the apps VM can be reached."""
    state, bad = await c.call("GET", "/apps"), []
    for item in state["catalog"]:
        name = item["id"]
        if name in [a["id"] for a in state["installed"]] or name not in os.environ.get("ONLY", name).split(","):
            continue
        begun = time.monotonic()
        try:
            await c.task((await c.call("POST", f"/apps/{name}/deploy", {}))["task"], 900)
            url = next(a for a in (await c.call("GET", "/apps"))["installed"] if a["id"] == name)["url"]
            code = None
            for _ in range(120):
                try:
                    async with c.http.get(url, timeout=aiohttp.ClientTimeout(total=10)) as reply:
                        code = reply.status
                        if code < 400:
                            break
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    pass
                await asyncio.sleep(2)
            assert code and code < 400, f"{url} answered {code}"
            ok(f"{name} answered {code} after {time.monotonic() - begun:.0f}s")
        except AssertionError as err:
            bad.append(f"{name}: {err}")
            print(f"         FAILED {bad[-1][:600]}", flush=True)
        if name in [a["id"] for a in (await c.call("GET", "/apps"))["installed"]]:
            await c.task((await c.call("DELETE", f"/apps/{name}?data=delete"))["task"], 300)
    assert not bad, f"{len(bad)} apps failed"


async def main():
    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(cookie_jar=jar, connector=aiohttp.TCPConnector(ssl=False)) as http:
        c = Client(http)
        await c.call("POST", "/login", {"user": "root", "password": "wrong-password"}, expect=401)
        await c.call("POST", "/login", {"user": "root", "password": os.environ["REXEROS_PASSWORD"]})
        node = (await c.call("GET", "/overview"))["node"]
        assert node["kvm"], "hardware virtualization is off"
        ok(f"signed in to {node['hostname']} {node['version']}, KVM on")
        async with c.ws("shell") as ws:
            await ws.send_bytes(b"echo host-$((40+2))\n")
            await read_until(ws, b"host-42")
        ok("host shell works")
        for g in (await c.call("GET", "/overview"))["guests"]:  # left by a failed run
            if g["name"].startswith("smoke-"):
                base = f"/{'vms' if g['kind'] == 'vm' else 'containers'}/{g['id']}"
                if g["status"] != "stopped":
                    await c.call("POST", f"{base}/action", {"action": "stop"})
                await c.guest(g["id"], lambda x: x["status"] == "stopped", 20, "stop")
                await c.call("DELETE", base)
        tests = {"vm": test_vm, "container": test_container, "apps": test_apps, "catalog": test_catalog}
        results = await asyncio.gather(*(tests[p](c) for p in PARTS), return_exceptions=True)
        bad = [f"{p}: {r!r}" for p, r in zip(PARTS, results) if r is not None]
        print("\n".join(["FAILED", *bad]) if bad else "ALL PASSED")
        return bool(bad)


sys.exit(asyncio.run(main()))
