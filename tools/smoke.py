#!/usr/bin/env python3
"""Exercise a running RexerOS server through its API.

    REXEROS_PASSWORD=... tools/smoke.py https://192.168.1.50:8006 [vm] [container] [apps] [catalog] [v2] [devices]

Everything it creates is removed again, except the app store VM.
"""
import asyncio
import base64
import hmac
import json
import os
import re
import struct
import sys
import time

import aiohttp

URL = sys.argv[1].rstrip("/")
PARTS = sys.argv[2:] or ["vm", "container"]
ALPINE = "https://dl-cdn.alpinelinux.org/alpine/v3.22/releases/x86_64/alpine-virt-3.22.0-x86_64.iso"
START = time.monotonic()
PATIENCE = float(os.environ.get("PATIENCE", 1))  # more for a slow server, such as a VM inside a VM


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
        end = time.monotonic() + limit * PATIENCE
        while time.monotonic() < end:
            task = next(t for t in (await self.call("GET", "/overview"))["tasks"] if t["id"] == number)
            if task["state"] != "running":
                assert task["state"] == "ok", f"{task['title']}: {task['log']}"
                return task
            await asyncio.sleep(1)
        raise AssertionError(f"{task['title']} took more than {limit}s: {task['log'][-3:]}")

    async def guest(self, number, check, limit, what):
        end, found = time.monotonic() + limit * PATIENCE, None
        while time.monotonic() < end:
            found = next((g for g in (await self.call("GET", "/overview"))["guests"] if g["id"] == number), None)
            if check(found):
                return found
            await asyncio.sleep(1)
        raise AssertionError(f"guest {number}: {what} did not happen within {limit}s: {found}")

    async def named(self, name):
        """The guest with this name; a new one takes a few seconds to be listed."""
        for _ in range(int(15 * PATIENCE)):
            for g in (await self.call("GET", "/overview"))["guests"]:
                if g["name"] == name:
                    return g
            await asyncio.sleep(1)
        raise AssertionError(f"{name} was not listed")

    def ws(self, path):
        return self.http.ws_connect(f"{URL}/api/ws/{path}", origin=URL)


async def read_until(ws, want, limit=20):
    data = b""
    async with asyncio.timeout(limit * PATIENCE):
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


async def host(c, command, limit=60):
    """Run a command in the server's shell and return what it printed."""
    async with c.ws("shell") as ws:
        await ws.send_str(json.dumps({"rows": 50, "cols": 400}))
        packed = base64.b64encode(command.encode()).decode()
        await ws.send_bytes(f"echo BEG''IN; echo {packed} | base64 -d | bash 2>&1; echo EN''D$?\n".encode())
        data = b""
        async with asyncio.timeout(limit * PATIENCE):
            while not (found := re.search(rb"BEGIN\s(.*)END(\d+)\s", data, re.S)):
                message = await ws.receive()
                assert message.type == aiohttp.WSMsgType.BINARY, f"{command}: the shell closed. {data[-300:]!r}"
                data += message.data
    return found[1].decode(errors="replace").replace("\r", "").strip(), int(found[2])


async def sure(c, command, limit=60):
    out, code = await host(c, command, limit)
    assert code == 0, f"{command}: {out[-600:]}"
    return out


async def make_container(c, name):
    release = (await c.call("GET", "/containers/images"))["alpine"][0]
    made = await c.call("POST", "/containers", {"name": name, "distro": "alpine", "release": release, "memory": 256})
    await c.task(made["task"], 180)
    return await c.guest(made["id"], lambda g: g and g["status"] == "running" and g["ip"], 60, "address")


async def drop(c, kind, number):
    await c.call("POST", f"/{kind}/{number}/action", {"action": "stop"})
    await c.guest(number, lambda g: g["status"] == "stopped", 30, "stop")
    await c.call("DELETE", f"/{kind}/{number}")


async def test_users(c):
    if "smoke-op" in [u["name"] for u in await c.call("GET", "/users")]:  # left by a failed run
        await c.call("DELETE", "/users/smoke-op")
    await c.call("POST", "/users", {"name": "smoke-op", "password": "operator-pw", "role": "operator"})
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                     connector=aiohttp.TCPConnector(ssl=False)) as http:
        op, who = Client(http), {"user": "smoke-op", "password": "operator-pw"}
        await op.call("POST", "/login", who)
        await op.call("GET", "/overview")
        for method, path in (("GET", "/users"), ("POST", "/vms"), ("PUT", "/firewall"), ("POST", "/power")):
            await op.call(method, path, None if method == "GET" else {}, expect=403)
        start = await op.call("POST", "/account/totp", {"step": "start"})
        assert len(start["qr"]) >= 21

        def code(step):
            key = hmac.digest(base64.b32decode(start["secret"]), struct.pack(">Q", int(time.time()) // 30 + step), "sha1")
            at = key[-1] & 15
            return f"{(struct.unpack('>I', key[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"
        await op.call("POST", "/account/totp", {"step": "confirm", "code": code(0)})
        assert (await op.call("POST", "/login", who, expect=401))["need_code"]
        await op.call("POST", "/login", {**who, "code": code(1)})
        await sure(c, "/usr/local/sbin/rexeros-reset-2fa 2>&1 | grep -q 'does not use'")
        await c.call("DELETE", "/users/smoke-op")
        await op.call("GET", "/overview", expect=401)
    ok("operator role, two-factor sign-in and removal of a user")


async def test_pool(c):
    if "tank" in (await c.call("GET", "/overview"))["storages"]:  # left by a failed run
        state = await c.call("GET", "/backups")
        for job in state["jobs"]:
            await c.call("DELETE", f"/backup-jobs/{job['id']}")
        for item in state["backups"]:
            if item["guest_name"].startswith("data-"):
                await c.call("DELETE", f"/backups/{item['storage']}/{item['name']}")
        await c.call("DELETE", "/pools/tank")
    disks = [d["path"] for d in await c.call("GET", "/disks")]
    assert len(disks) == 2, disks
    used = next(d for d in ("/dev/sda", "/dev/sdb", "/dev/sdc") if d not in disks)  # the system disk
    await c.call("POST", "/pools", {"name": "tank", "layout": "mirror", "disks": [used, disks[0]]}, expect=400)
    await c.call("POST", "/pools", {"name": "tank", "layout": "mirror", "disks": disks})
    pool = (await c.call("GET", "/storage"))["pools"][1]
    assert pool["health"] == "ONLINE" and "mirror" in pool["detail"] and pool["total"] > 10 << 30, pool
    assert not await c.call("GET", "/disks")
    await c.call("POST", "/pools/tank/scrub", {})
    ok("made a mirrored ZFS pool")


async def test_vm_data(c, firmware):
    """Snapshots and backups must bring back the exact data. Needs the pool."""
    number = (await c.call("POST", "/vms", {"name": f"data-{firmware}", "firmware": firmware, "cores": 1, "memory": 512, "disk": 4,
                                            "os": "windows" if firmware == "uefi" else "linux", "storage": "tank",
                                            "start": False, "autostart": True}))["id"]
    base, disk = f"/vms/{number}", f"/mnt/rexeros/tank/images/{number}.qcow2"
    await sure(c, f"qemu-io -c 'write -P 1 0 64M' {disk}")

    async def snap(name):
        await c.task((await c.call("POST", f"{base}/snapshots", {"name": name}))["task"], 60)
    await snap("off")
    await sure(c, f"qemu-io -c 'write -P 2 0 64M' {disk}")
    await c.call("POST", f"{base}/action", {"action": "start"})
    await c.guest(number, lambda g: g["status"] == "running" and g["iface"] == f"vm{number}", 60, "start")
    await snap("live")
    await snap("spare")
    await c.call("DELETE", f"{base}/snapshots/spare")
    assert [s["name"] for s in await c.call("GET", f"{base}/snapshots")] == ["off", "live"]
    await c.task((await c.call("POST", f"{base}/backup", {"storage": "local"}))["task"], 200)  # while running
    await c.call("POST", f"{base}/action", {"action": "stop"})
    await c.guest(number, lambda g: g["status"] == "stopped", 30, "stop")
    await c.task((await c.call("POST", f"{base}/snapshots/off/restore", {}))["task"], 60)
    await sure(c, f"qemu-io -r -c 'read -P 1 0 64M' {disk} | grep -v -i fail")
    await c.task((await c.call("POST", f"{base}/snapshots/live/restore", {}))["task"], 60)
    await sure(c, f"qemu-io -r -c 'read -P 2 0 64M' {disk} | grep -v -i fail")
    ok(f"{firmware} VM on ZFS: snapshots taken off and running bring back the right data")

    backup = next(b for b in (await c.call("GET", "/backups"))["backups"] if b["guest"] == number)
    where = {"storage": "local", "name": backup["name"]}
    await sure(c, f"qemu-io -c 'write -P 3 0 64M' {disk}")
    await c.task((await c.call("POST", "/backups/restore", {**where, "copy": True}))["task"], 200)
    copy = await c.named(f"data-{firmware}-copy")
    old = await c.guest(number, lambda g: g, 5, "listing")
    assert copy["mac"] != old["mac"] and copy["disk_path"].startswith("/var/lib/rexeros/images/")
    await sure(c, f"qemu-io -r -c 'read -P 2 0 64M' {copy['disk_path']} | grep -v -i fail")
    await c.call("POST", f"/vms/{copy['id']}/action", {"action": "start"})
    await c.guest(copy["id"], lambda g: g["status"] == "running", 60, "start of the copy")
    await drop(c, "vms", copy["id"])
    await c.task((await c.call("POST", "/backups/restore", {**where, "target": "tank"}))["task"], 200)
    await sure(c, f"qemu-io -r -c 'read -P 2 0 64M' {disk} | grep -v -i fail")
    new = await c.guest(number, lambda g: g and g["autostart"], 10, "listing with its settings")
    assert new["mac"] == old["mac"] and new["firmware"] == firmware
    await c.call("POST", f"{base}/action", {"action": "start"})
    await c.guest(number, lambda g: g["status"] == "running", 60, "start after restore")
    await drop(c, "vms", number)
    await c.call("DELETE", f"/backups/local/{backup['name']}")
    ok(f"{firmware} VM: live backup restored as a copy and in place")


async def test_ct_data(c):
    guest = await make_container(c, "data-ct")
    number, base = guest["id"], f"/containers/{guest['id']}"
    inside = f"lxc-attach -n {number} --clear-env -- /bin/sh -c "
    await sure(c, inside + "'echo one > /root/f; chown 1000 /root/f'")
    await c.task((await c.call("POST", f"{base}/snapshots", {"name": "first"}))["task"], 120)
    await sure(c, inside + "'echo two > /root/f'")
    await c.call("POST", "/backup-jobs", {"guests": [number], "time": "03:00", "days": [0], "storage": "tank", "keep": 1})
    job = (await c.call("GET", "/backups"))["jobs"][0]["id"]
    for _ in range(2):
        await c.task((await c.call("POST", f"/backup-jobs/{job}/run", {}))["task"], 200)
    state = await c.call("GET", "/backups")
    kept = [b for b in state["backups"] if b["guest"] == number]
    assert len(kept) == 1 and kept[0]["storage"] == "tank" and state["jobs"][0]["result"]["ok"], state
    ok("container: snapshot while running, and a schedule that keeps one backup")
    await c.call("POST", f"{base}/action", {"action": "shutdown"})
    await c.guest(number, lambda g: g["status"] == "stopped", 30, "shutdown")
    await c.task((await c.call("POST", f"{base}/snapshots/first/restore", {}))["task"], 120)
    await c.call("POST", f"{base}/action", {"action": "start"})
    assert (await sure(c, inside + "'cat /root/f; stat -c %u /root/f'")).split() == ["one", "1000"]
    await c.task((await c.call("POST", "/backups/restore", {"storage": "tank", "name": kept[0]["name"], "copy": True}))["task"], 200)
    copy = await c.named("data-ct-copy")
    await c.call("POST", f"/containers/{copy['id']}/action", {"action": "start"})
    copy = await c.guest(copy["id"], lambda g: g["ip"], 40, "address of the copy")
    assert copy["mac"] != guest["mac"]
    assert await sure(c, inside.replace(str(number), str(copy["id"])) + "'cat /root/f; hostname'") == "two\ndata-ct-copy"
    ok("container: went back to the snapshot, and restored the backup as a copy")

    serve = "'mkdir -p /srv/w; echo hello > /srv/w/index.html; httpd -p 8080 -h /srv/w; httpd -p 9090 -h /srv/w' "
    await sure(c, "lxc-attach -n %d --clear-env -- /bin/sh -c 'which httpd || apk add busybox-extras >/dev/null'" % number, 90)
    await sure(c, inside + serve)
    other = f"lxc-attach -n {copy['id']} --clear-env -- /bin/sh -c "
    target = (await c.guest(number, lambda g: g["ip"], 40, "address"))["ip"]

    async def reach(port):
        return (await host(c, other + f"'wget -T 3 -qO- http://{target}:{port}/'"))[0] == "hello"
    assert await reach(8080) and await reach(9090)
    rules = [{"protocol": "tcp", "ports": "8080", "source": f"{copy['ip']}/32"}]
    await c.call("PUT", f"{base}/firewall", {"enabled": True, "rules": rules})
    assert await reach(8080) and not await reach(9090)
    rules[0]["source"] = "192.0.2.1/32"
    await c.call("PUT", f"{base}/firewall", {"enabled": True, "rules": rules})
    assert not await reach(8080)
    await sure(c, inside + "'wget -T 8 -qO /dev/null http://dl-cdn.alpinelinux.org/alpine/'")  # its own traffic is free
    await sure(c, f"systemctl restart lxc@{number}; sleep 4; nft list table bridge rexeros | grep -q 'oifname \"ct{number}\"'")
    await c.guest(number, lambda g: g["ip"], 40, "address by DHCP behind the firewall")
    ok("container firewall lets in only what the rules allow")

    gate = f"'nc -w 3 -z {(await sure(c, 'hostname -I')).split()[0]} 22'"
    assert (await host(c, other + gate))[1] == 0
    await c.call("PUT", "/firewall", {"enabled": True, "source": "", "rules": []})
    assert (await host(c, other + gate))[1] != 0
    await sure(c, "nft -c -f /etc/rexeros/firewall.nft")
    await c.call("PUT", "/firewall", {"enabled": False, "source": "", "rules": []})
    ok("server firewall blocks SSH and keeps the dashboard open")
    await drop(c, "containers", copy["id"])
    await drop(c, "containers", number)
    await c.call("DELETE", "/pools/tank", expect=400)  # still has a schedule and a backup
    await c.call("DELETE", f"/backup-jobs/{job}")
    await c.call("DELETE", f"/backups/tank/{kept[0]['name']}")


async def test_v2(c):
    await test_users(c)
    await test_pool(c)
    results = await asyncio.gather(test_vm_data(c, "bios"), test_ct_data(c), return_exceptions=True)
    results += await asyncio.gather(test_vm_data(c, "uefi"), return_exceptions=True)
    bad = [r for r in results if r]
    if bad:
        raise AssertionError("; ".join(map(repr, bad)))
    await c.call("DELETE", "/pools/tank")
    assert len(await c.call("GET", "/disks")) == 2
    ok("destroyed the empty pool; its disks can be used again")


async def reboot(c):
    before = (await c.call("GET", "/overview"))["node"]["uptime"]
    await c.call("POST", "/power", {"action": "reboot"})
    for _ in range(int(150 * PATIENCE)):
        await asyncio.sleep(1)
        try:
            async with asyncio.timeout(5):
                await c.call("POST", "/login", {"user": "root", "password": os.environ["REXEROS_PASSWORD"]})
                if (await c.call("GET", "/overview"))["node"]["uptime"] < before:
                    return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, AssertionError):
            pass
    raise AssertionError("the server did not come back")


async def test_devices(c):
    """Give a spare network card to a VM. Restarts the server. Needs the machine from test-iso.sh."""
    async def state():
        return (await c.call("GET", "/system"))["passthrough"]

    if not (await state())["iommu"]:
        await c.task((await c.call("POST", "/passthrough/iommu", {}))["task"], 120)
        await reboot(c)
        assert (await state())["iommu"], "the IOMMU is still off"
        ok("turned the IOMMU on")
    rows = (await state())["devices"]
    card = next(d for d in rows if d["id"] == "8086:10d3")
    assert not card["reserved"], "the card is still reserved from an earlier run"
    busy = [d for d in rows if d["problem"]]
    assert any("network" in d["problem"] for d in busy) and any("disk" in d["problem"] for d in busy), rows
    for device in busy:
        task = (await c.call("PUT", f"/passthrough/{device['address']}", {"reserve": True}))["task"]
        try:
            await c.task(task, 60)
        except AssertionError as err:
            assert "cannot be reserved" in str(err)
        else:
            raise AssertionError(f"reserved a device in use: {device}")
    path = f"/passthrough/{card['address']}"
    await c.task((await c.call("PUT", path, {"reserve": True}))["task"], 200)
    spec = {"name": "smoke-pci", "firmware": "uefi", "cores": 1, "memory": 512, "disk": 1, "start": False}
    vm = (await c.call("POST", "/vms", spec))["id"]
    await c.call("PATCH", f"/vms/{vm}", {"pci": [card["address"]]}, expect=400)  # not before the restart
    assert (await state())["restart"]
    await reboot(c)
    now = await state()
    assert next(d for d in now["devices"] if d["address"] == card["address"])["ready"] and not now["restart"], now
    ok("reserved a network card; the server released it at the restart, and kept the devices it needs")
    await c.call("PATCH", f"/vms/{vm}", {"pci": [card["address"]]})
    other = (await c.call("POST", "/vms", {**spec, "name": "smoke-pci2"}))["id"]
    await c.guest(vm, lambda g: g["pci"] == [card["address"]], 15, "the device")
    await c.call("PATCH", f"/vms/{other}", {"pci": [card["address"]]}, expect=400)
    await c.call("DELETE", f"/vms/{other}")
    await c.call("POST", f"/vms/{vm}/action", {"action": "start"})
    await c.guest(vm, lambda g: g["status"] == "running", 30, "start")
    # Listed only after the VM's firmware has numbered its devices.
    look = f"virsh qemu-monitor-command {vm} --hmp 'info pci' | grep -i 8086:10d3"
    seen = await sure(c, f"for i in $(seq 60); do {look} && exit 0; sleep 1; done; exit 1", 80)
    ok(f"the VM runs with the card: {seen.strip()}")
    await c.call("PATCH", f"/vms/{vm}", {"pci": []}, expect=400)  # it runs
    await c.task((await c.call("POST", f"/vms/{vm}/snapshots", {"name": "live"}))["task"], 60)
    await c.task((await c.call("POST", f"/vms/{vm}/backup", {"storage": "local"}))["task"], 120)
    backup = next(b for b in (await c.call("GET", "/backups"))["backups"] if b["guest"] == vm)
    await c.task((await c.call("POST", "/backups/restore", {"storage": "local", "name": backup["name"], "copy": True}))["task"], 120)
    copy = await c.named("smoke-pci-copy")
    assert copy["pci"] == []
    await c.call("DELETE", f"/vms/{copy['id']}")
    await c.call("DELETE", f"/backups/local/{backup['name']}")
    ok("snapshot and backup work with the card in use, and a copy does not take it along")
    try:
        await c.task((await c.call("PUT", path, {"reserve": False}))["task"], 60)
    except AssertionError as err:
        assert "Remove the device from smoke-pci" in str(err)
    else:
        raise AssertionError("gave back a device that a VM uses")
    await drop(c, "vms", vm)
    await c.guest(vm, lambda g: g is None, 15, "deletion")
    await c.task((await c.call("PUT", path, {"reserve": False}))["task"], 200)
    await reboot(c)
    assert next(d for d in (await state())["devices"] if d["address"] == card["address"])["driver"] == "e1000e"
    ok("gave the card back to the server")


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
            code = 0
            for _ in range(120):
                # curl copes with closed connections and redirects the way browsers do
                proc = await asyncio.create_subprocess_exec("curl", "-skL", "-m", "10", "-o", "/dev/null", "-w", "%{http_code}",
                                                            url, stdout=asyncio.subprocess.PIPE)
                code = int((await proc.communicate())[0] or 0)
                if 200 <= code < 400:
                    break
                await asyncio.sleep(2)
            assert 200 <= code < 400, f"{url} answered {code}"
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
            if g["name"].startswith(("smoke-", "data-")):
                base = f"/{'vms' if g['kind'] == 'vm' else 'containers'}/{g['id']}"
                if g["status"] != "stopped":
                    await c.call("POST", f"{base}/action", {"action": "stop"})
                await c.guest(g["id"], lambda x: x["status"] == "stopped", 20, "stop")
                await c.call("DELETE", base)
        tests = {"vm": test_vm, "container": test_container, "apps": test_apps, "catalog": test_catalog, "v2": test_v2, "devices": test_devices}
        results = await asyncio.gather(*(tests[p](c) for p in PARTS), return_exceptions=True)
        bad = [f"{p}: {r!r}" for p, r in zip(PARTS, results) if r is not None]
        print("\n".join(["FAILED", *bad]) if bad else "ALL PASSED")
        return bool(bad)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
