#!/usr/bin/env python3
"""Exercise a running RexerOS server through its API.

    REXEROS_PASSWORD=... tools/smoke.py https://192.168.1.50:8006 [vm] [container] [apps] [catalog] [v2] [devices] [cluster]

cluster needs OTHER=address of a second server with the same password.
Everything it creates is removed again.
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
    def __init__(self, http, node=""):
        self.http, self.base = http, f"{URL}/api{node and '/nodes/' + node}"  # another server of the cluster, if given

    async def call(self, method, path, body=None, expect=200):
        begun = time.monotonic()
        async with self.http.request(method, f"{self.base}{path}", json=body, headers={"X-RexerOS": "1"}) as reply:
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
        return self.http.ws_connect(f"{self.base}/ws/{path}", origin=URL)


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


async def serial(c, number, talk, limit=60):
    """Type on a VM's serial line through the server's shell. talk is a list of (wait for this, then send this)."""
    out = b""
    async with c.ws("shell") as ws:
        await ws.send_str(json.dumps({"rows": 50, "cols": 200}))
        await ws.send_bytes(f"virsh console {number} --force\n".encode())
        await read_until(ws, b"Escape character")
        await ws.send_bytes(b"\n")
        for want, send in talk:
            out = await read_until(ws, want, limit)
            await ws.send_bytes(send)
        await ws.send_bytes(b"\x1d")
    return out


async def moved(c, there, node, kind, number, limit=300, **options):
    await c.task((await c.call("POST", f"/{kind}/{number}/move", {"node": node, **options}))["task"], limit)
    await c.guest(number, lambda g: g is None, 15, "leaving the first server")
    return await there.guest(number, lambda g: g, 15, "arriving on the second server")


async def test_cluster(c):
    """Join OTHER, manage it from here, move guests there and back, and take it out again."""
    other, secret = os.environ["OTHER"], os.environ["REXEROS_PASSWORD"]
    state = (await c.call("GET", "/cluster"))["cluster"]
    if not state:
        found = await c.call("POST", "/cluster/look", {"address": other})
        await c.call("POST", "/cluster/members", {**found, "password": "wrong-password"}, expect=400)
        await c.call("POST", "/cluster/members", {**found, "password": secret})
        state = (await c.call("GET", "/cluster"))["cluster"]
    node = next(m["id"] for m in state["members"] if not m["me"])
    there = Client(c.http, node)
    for one in (c, there):  # each sees the other
        for _ in range(15):
            members = (await one.call("GET", "/overview"))["cluster"]["members"]
            if all(m["me"] or m["online"] for m in members):
                break
            await asyncio.sleep(1)
        else:
            raise AssertionError(f"not online: {members}")
    names = [await sure(one, "hostname") for one in (c, there)]
    assert names[0] != names[1], names
    ok(f"{names[0]} manages {names[1]}, also its shell")
    await there.call("POST", "/cluster/leave", {}, expect=403)
    await sweep(there)

    ct = await make_container(c, "smoke-move")
    number, base = ct["id"], f"/containers/{ct['id']}"
    await sure(c, f"lxc-attach -n {number} -- sh -c 'echo kept >/root/mark'")
    await c.task((await c.call("POST", f"{base}/snapshots", {"name": "first"}))["task"], 60)
    rule = {"protocol": "tcp", "ports": "22", "source": "", "note": "x"}
    await c.call("PUT", f"{base}/firewall", {"enabled": True, "rules": [rule]})
    await moved(c, there, node, "containers", number)
    await there.guest(number, lambda g: g["status"] == "running" and g["mac"] == ct["mac"] and g["ip"], 40, "running there")
    assert await sure(there, f"lxc-attach -n {number} -- cat /root/mark") == "kept"
    assert [s["name"] for s in await there.call("GET", f"{base}/snapshots")] == ["first"]
    assert (await there.call("GET", f"{base}/firewall"))["rules"] == [rule]
    await sure(c, f"test ! -e /var/lib/lxc/{number} -a ! -e /var/lib/rexeros/ct-snapshots/{number}")
    ok("moved a running container with its files, snapshot, firewall and address")
    mine = next(m["id"] for m in state["members"] if m["me"])
    await moved(there, c, mine, "containers", number)
    await drop(c, "containers", number)
    ok("and back")

    name = "smoke-alpine.iso"
    for one in (c, there):
        if name not in [i["name"] for i in (await one.call("GET", "/storage"))["isos"]]:
            await one.task((await one.call("POST", "/isos", {"url": ALPINE, "name": name}))["task"], 120)
    for firmware in os.environ.get("FIRMWARES", "bios uefi").split():
        vm = (await c.call("POST", "/vms", {"name": f"smoke-live-{firmware}", "firmware": firmware, "cores": 1, "memory": 512,
                                            "disk": 2, "iso": name, "cpu_type": "portable"}))["id"]
        await serial(c, vm, [(b"login:", b"root\n"), (b"# ", b"echo in-memory >/dev/shm/mark; dd if=/dev/urandom of=/dev/vda bs=1M "
                             b"count=300 2>/dev/null; sync; md5sum /dev/vda >/dev/shm/sum; echo re''ady\n"), (b"ready", b"\n")], 200)
        before = next(g for g in (await c.call("GET", "/overview"))["guests"] if g["id"] == vm)
        await moved(c, there, node, "vms", vm, mode="live")
        now = await there.guest(vm, lambda g: g["status"] == "running", 10, "running there")
        assert now["mac"] == before["mac"] and now["name"] == before["name"], (before, now)
        out = await serial(there, vm, [(b"# ", b"cat /dev/shm/mark; echo 3 >/proc/sys/vm/drop_caches; md5sum -c /dev/shm/sum; echo do''ne\n"),
                                       (b"done", b"\n")], 120)
        assert b"in-memory" in out and b"OK" in out, out
        async with there.ws(f"vnc/{vm}") as ws:
            await read_until(ws, b"RFB 003.008")
        await sure(c, f"! ls /var/lib/rexeros/images/{vm}.qcow2 /var/lib/libvirt/qemu/nvram/{vm}_VARS.fd 2>/dev/null; ! virsh dominfo {vm} 2>/dev/null")
        ok(f"moved a running {firmware} VM: its memory and disk are intact and it kept its console")
        # It must also start again from what was saved there, and move back switched off, with a snapshot.
        await there.call("POST", f"/vms/{vm}/action", {"action": "stop"})
        await there.guest(vm, lambda g: g["status"] == "stopped", 20, "stop")
        await there.task((await there.call("POST", f"/vms/{vm}/snapshots", {"name": "clean"}))["task"], 60)
        await moved(there, c, mine, "vms", vm)
        assert [s["name"] for s in await c.call("GET", f"/vms/{vm}/snapshots")] == ["clean"]
        await c.call("POST", f"/vms/{vm}/action", {"action": "start"})
        await c.call("POST", f"/vms/{vm}/move", {"node": node, "mode": "live"}, expect=400)  # it has a snapshot
        await drop(c, "vms", vm)
        ok("moved it back switched off, with its snapshot, and started it")
    for one in (c, there):
        await one.call("DELETE", f"/isos/{name}")

    small = {"disk": 1, "memory": 128, "start": False}
    first = (await c.call("POST", "/vms", {"name": "smoke-a", **small}))["id"]
    await asyncio.sleep(8)  # until the other server has heard of it
    second = (await there.call("POST", "/vms", {"name": "smoke-b", **small}))["id"]
    assert first != second, "IDs should differ within a cluster"
    await c.call("DELETE", f"/vms/{first}")
    await there.call("DELETE", f"/vms/{second}")

    app = await install(c, "vaultwarden", {"WEB_PORT": 8443})
    await moved(c, there, node, "containers", int(app["id"]))
    app = await app_of(there, app["id"])
    assert await answers(app["url"]) == 200
    await there.task((await there.call("DELETE", f"/apps/{app['id']}"))["task"], 100)
    ok("moved an app, which answers from the second server")

    assert (await c.call("DELETE", f"/cluster/members/{node}"))["told"]
    assert (await c.call("GET", "/cluster"))["cluster"] is None
    ok("took the second server out of the cluster")


async def answers(url):
    """The page's status, as curl sees it: it copes with closed connections and redirects like a browser.
    With VIA="ssh ... host", curl runs on another machine, which can reach the app."""
    argv = [*os.environ.get("VIA", "").split(), "curl", "-skL", "-m", "10", "-o", "/dev/null", "-w", "%{http_code}", url]
    code = 0
    for _ in range(120):
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
        code = int((await proc.communicate())[0] or 0)
        if 200 <= code < 400:
            return code
        await asyncio.sleep(2)
    raise AssertionError(f"{url} answered {code}")


async def install(c, name, settings=None, limit=900):
    made = await c.call("POST", f"/apps/{name}/deploy", {"settings": settings or {}})
    await c.task(made["task"], limit)
    return await app_of(c, made["id"])


async def app_of(c, number):
    for _ in range(int(30 * PATIENCE)):
        app = next((a for a in (await c.call("GET", "/apps"))["installed"] if a["id"] == number), None)
        if app and app["state"] == "running" and app["url"]:
            return app
        await asyncio.sleep(1)
    raise AssertionError(f"app {number} is not running: {app}")


async def test_apps(c):
    """The store works without any setup, and an app is an ordinary container."""
    first = await install(c, "vaultwarden", {"WEB_PORT": 8443})
    assert first["url"].endswith(":8443") and await answers(first["url"]) == 200
    ok(f"installed vaultwarden on a fresh server: {first['url']}")
    second = await install(c, "vaultwarden", {"WEB_PORT": 8443})
    assert second["url"] != first["url"], "two apps got one address"
    ok(f"installed it once more, with its own address: {second['url']}")
    number, base = first["id"], f"/containers/{first['id']}"
    assert "Rocket has launched" in (text := (await c.call("GET", f"/apps/{number}/logs"))["text"]) and "\x1b" not in text
    inside = f"lxc-attach -n {number} -- "
    volume = "/var/lib/docker/volumes/vaultwarden_data/_data"
    await sure(c, f"{inside} sh -c 'echo kept > {volume}/mark; . /etc/os-release; echo $ID'")
    for action, state in (("stop", "stopped"), ("start", "running"), ("restart", "running"), ("update", "running")):
        await c.task((await c.call("POST", f"/apps/{number}/action", {"action": action}))["task"], 600)
        app = next(a for a in (await c.call("GET", "/apps"))["installed"] if a["id"] == number)
        assert app["state"] == state, (action, app)
    ok("read logs, stopped, started, restarted and updated it")
    await c.task((await c.call("POST", f"{base}/backup", {"storage": "local"}))["task"], 200)
    await c.task((await c.call("DELETE", f"/apps/{number}"))["task"], 100)
    assert number not in [a["id"] for a in (await c.call("GET", "/apps"))["installed"]]
    backup = next(b for b in (await c.call("GET", "/backups"))["backups"] if b["guest"] == int(number))
    await c.task((await c.call("POST", "/backups/restore", {"storage": "local", "name": backup["name"]}))["task"], 200)
    await c.task((await c.call("POST", f"/apps/{number}/action", {"action": "start"}))["task"], 200)
    app = await app_of(c, number)
    assert await sure(c, f"{inside} cat {volume}/mark") == "kept" and await answers(app["url"]) == 200
    ok("removed it, and got it back from its backup with its data")
    for app in (first, second):
        await c.task((await c.call("DELETE", f"/apps/{app['id']}"))["task"], 100)
    await c.call("DELETE", f"/backups/local/{backup['name']}")


async def test_catalog(c):
    """Install every app, or those in ONLY=a,b, open its page, and remove it. SPLIT=n runs n at once."""
    names = [a["id"] for a in (await c.call("GET", "/apps"))["catalog"]]
    names, bad = [n for n in names if n in os.environ.get("ONLY", n).split(",")], []

    async def one():
        while names:
            name, begun = names.pop(0), time.monotonic()
            before = {a["id"] for a in (await c.call("GET", "/apps"))["installed"]}
            try:
                app = await install(c, name)
                code = await answers(app["url"])
                ok(f"{name} answered {code} after {time.monotonic() - begun:.0f}s")
            except AssertionError as err:
                bad.append(f"{name}: {err}")
                print(f"         FAILED {bad[-1][:900]}", flush=True)
            for a in (await c.call("GET", "/apps"))["installed"]:
                if a["app"] == name and a["id"] not in before:
                    await c.task((await c.call("DELETE", f"/apps/{a['id']}"))["task"], 300)

    await asyncio.gather(*(one() for _ in range(int(os.environ.get("SPLIT", 1)))))
    assert not bad, f"{len(bad)} apps failed"


async def sweep(c):
    """Remove what a failed run left behind."""
    for g in (await c.call("GET", "/overview"))["guests"]:
        if g["name"].startswith(("smoke-", "data-")):
            base = f"/{'vms' if g['kind'] == 'vm' else 'containers'}/{g['id']}"
            if g["status"] != "stopped":
                await c.call("POST", f"{base}/action", {"action": "stop"})
            await c.guest(g["id"], lambda x: x["status"] == "stopped", 20, "stop")
            await c.call("DELETE", base)


async def main():
    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(cookie_jar=jar, connector=aiohttp.TCPConnector(ssl=False)) as http:
        c = Client(http)
        await c.call("POST", "/login", {"user": "root", "password": "wrong-password"}, expect=401)
        await c.call("POST", "/login", {"user": "root", "password": os.environ["REXEROS_PASSWORD"]})
        node = (await c.call("GET", "/overview"))["node"]
        assert node["kvm"] or os.environ.get("SLOW_VMS"), "hardware virtualization is off"
        ok(f"signed in to {node['hostname']} {node['version']}, KVM {'on' if node['kvm'] else 'off'}")
        async with c.ws("shell") as ws:
            await ws.send_bytes(b"echo host-$((40+2))\n")
            await read_until(ws, b"host-42")
        ok("host shell works")
        await sweep(c)
        tests = {"vm": test_vm, "container": test_container, "apps": test_apps, "catalog": test_catalog, "v2": test_v2, "devices": test_devices,
                 "cluster": test_cluster}
        results = await asyncio.gather(*(tests[p](c) for p in PARTS), return_exceptions=True)
        bad = [f"{p}: {r!r}" for p, r in zip(PARTS, results) if r is not None]
        print("\n".join(["FAILED", *bad]) if bad else "ALL PASSED")
        return bool(bad)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
