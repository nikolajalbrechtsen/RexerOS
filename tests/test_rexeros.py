"""Tests that need no hypervisor. Run with: python3 -m pytest tests"""
import asyncio
import base64
import json
import pathlib
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml
from aiohttp import web

ROOT = pathlib.Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from rexeros import apps, auth, backups, containers, firewall, passthrough, server, storage, updates, util, vms  # noqa: E402
from rexeros.auth import Auth  # noqa: E402

HEAD = {"X-RexerOS": "1"}


class FakeVMs:
    def __init__(self):
        self.made, self.actions = {}, []

    async def list(self):
        return [{"id": i, "name": s["name"], "iso": s.get("iso"), "status": "stopped", "ip": None}
                for i, s in self.made.items()]

    async def create(self, vmid, spec):
        await asyncio.sleep(0)
        self.made[vmid] = spec

    async def action(self, vmid, action):
        self.actions.append((vmid, action))


class FakeContainers(containers.Containers):
    def ids(self):
        return [100]

    async def list(self):
        return []


class FakeSystem:
    def sample_cpu(self):
        pass

    def info(self):
        return {"hostname": "test"}


@pytest.fixture
async def client(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ISOS", str(tmp_path))
    monkeypatch.setattr(apps, "ROOT", str(tmp_path / "apps"))
    fake = FakeVMs()
    login = Auth(check=lambda user, password: password == "right", path=str(tmp_path / "users.json"))
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(firewall, "RULES", str(tmp_path / "rules.nft"))

    async def nft(*_argv, **_options):
        return 0, ""

    monkeypatch.setattr(firewall, "run", nft)
    st = server.State(fake, FakeContainers(), FakeSystem(), apps.Apps(fake, str(ROOT / "catalog")), login, util.Tasks(),
                      storage.Storages(str(tmp_path / "s.json")), firewall.Firewall(str(tmp_path / "f.json")),
                      str(tmp_path / "jobs.json"),
                      updates.Updates("0.3.0", str(tmp_path / "u.json"), str(tmp_path / "update"), str(tmp_path / "token")),
                      passthrough.Passthrough(str(tmp_path / "vfio.conf")))
    st.updates.data["auto"] = False  # no network in tests
    # The test server has no TLS, so carry the Secure cookie by hand.
    made = await aiohttp_client(server.make_app(st, background=False))
    made.st, made.iso_dir = st, tmp_path
    return made


async def sign_in(client, user="root", password="right"):
    reply = await client.post("/api/login", json={"user": user, "password": password}, headers=HEAD)
    assert reply.status == 200
    cookie = reply.cookies["rexeros"]
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Strict"
    return {**HEAD, "Cookie": f"rexeros={cookie.value}"}


async def test_every_api_route_needs_a_session(client):
    checked = 0
    for route in client.app.router.routes():
        path = route.resource.canonical
        if not path.startswith("/api/") or path == "/api/login" or route.method == "HEAD":
            continue
        path = re.sub(r"\{kind[^}]*\}", "vms", path)
        path = re.sub(r"\{[^}]*\}", "100", path)
        reply = await client.request(route.method, path, headers=HEAD)
        assert reply.status == 401, (route.method, path)
        checked += 1
    assert checked > 20


async def test_requests_from_other_sites_are_refused(client):
    head = await sign_in(client)
    del head["X-RexerOS"]
    assert (await client.post("/api/power", json={"action": "reboot"}, headers=head)).status == 403
    for origin in (None, "https://evil.example"):
        extra = {"Origin": origin} if origin else {}
        assert (await client.get("/api/ws/shell", headers={**head, **extra})).status == 403


async def test_login_limits_and_user(client):
    for user in ("daemon", "root"):
        reply = await client.post("/api/login", json={"user": user, "password": "bad"}, headers=HEAD)
        assert reply.status == 401
    assert (await client.post("/api/login", json={"user": "daemon", "password": "right"}, headers=HEAD)).status == 401
    replies = await asyncio.gather(*(client.post("/api/login", json={"user": "root", "password": "x"}, headers=HEAD)
                                     for _ in range(6)))
    assert [r.status for r in replies].count(401) == 2
    assert (await client.post("/api/login", json={"user": "root", "password": "right"}, headers=HEAD)).status == 429


async def test_logout_ends_the_session(client):
    head = await sign_in(client)
    assert (await client.get("/api/overview", headers=head)).status == 200
    await client.post("/api/logout", json={}, headers=head)
    assert (await client.get("/api/overview", headers=head)).status == 401


async def test_parallel_vms_get_different_ids(client):
    head = await sign_in(client)
    replies = await asyncio.gather(*(client.post("/api/vms", json={"name": f"vm{i}"}, headers=head) for i in range(5)))
    ids = [(await r.json())["id"] for r in replies]
    assert sorted(ids) == [101, 102, 103, 104, 105]  # 100 is a container


async def test_iso_upload_checks(client):
    head = await sign_in(client)
    assert (await client.put("/api/isos/debian.iso", data=b"data", headers=head)).status == 200
    assert (client.iso_dir / "debian.iso").read_bytes() == b"data"
    assert (await client.put("/api/isos/debian.iso", data=b"other", headers=head)).status == 400
    for bad in ("x.txt", "..%2f..%2fx.iso", ".hidden.iso", "a%20b.iso"):
        assert (await client.put(f"/api/isos/{bad}", data=b"x", headers=head)).status in (400, 404), bad
    assert [p.name for p in client.iso_dir.iterdir() if p.is_file()] == ["debian.iso"]


async def test_iso_in_use_is_kept(client):
    head = await sign_in(client)
    (client.iso_dir / "a.iso").write_bytes(b"x")
    client.st.vms.made[101] = {"name": "box", "iso": "a.iso"}
    reply = await client.delete("/api/isos/a.iso", headers=head)
    assert reply.status == 400 and "box" in (await reply.json())["error"]


@pytest.mark.parametrize("body", [
    {}, {"name": "a b"}, {"name": "-x"}, {"name": "x-"}, {"name": "<x>"}, {"name": "a" * 64}, {"name": 5},
    {"name": "x", "cores": 0}, {"name": "x", "cores": True}, {"name": "x", "memory": "2048"},
    {"name": "x", "iso": "../x.iso"}, {"name": "x", "os": "dos"}, {"name": "x", "firmware": "none"},
])
def test_bad_vm_requests(body):
    with pytest.raises(util.ApiError):
        vms.parse_create(body)


@pytest.mark.parametrize("os_type,kvm", [("linux", True), ("windows", True), ("linux", False)])
def test_vm_xml(os_type, kvm):
    spec = {**vms.parse_create({"name": "box", "os": os_type, "iso": "a.iso"}), "disk_path": "/d/101.qcow2"}
    root = ET.fromstring(vms.build_xml(101, spec, kvm))
    assert root.get("type") == ("kvm" if kvm else "qemu")
    assert root.findtext("name") == "101" and root.findtext("title") == "box"
    assert root.find("devices/graphics/listen").get("type") == "socket"  # no VNC port on the network
    assert root.find("devices/serial") is not None  # needed by Debian cloud images
    assert (root.find("devices/tpm") is not None) == (os_type == "windows")
    assert root.find("devices/disk[@device='disk']/target").get("bus") == ("sata" if os_type == "windows" else "virtio")


def test_container_config_round_trip():
    conf = containers.parse_config(containers.build_config(101, "web", 2, 512, "02:00:00:00:00:01"))
    assert conf["lxc.uts.name"] == "web" and conf["lxc.cgroup2.memory.max"] == str(512 * 1048576)
    assert conf["lxc.idmap"].endswith("100000 65536")  # unprivileged


@pytest.mark.parametrize("body", [{"name": "x"}, {"name": "x", "distro": "deb ian", "release": "a"},
                                  {"name": "x", "distro": "debian", "release": "a;b"}])
def test_bad_container_requests(body):
    with pytest.raises(util.ApiError):
        containers.Containers.parse_create(body)


def test_hostname_never_follows_links(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    etc = tmp_path / "ct" / "etc"
    etc.mkdir(parents=True)
    (etc / "hostname").write_text("a-long-old-name")
    containers.write_hostname(str(tmp_path / "ct"), "web")
    assert (etc / "hostname").read_text() == "web\n"
    (etc / "hostname").unlink()
    (etc / "hostname").symlink_to(outside)
    containers.write_hostname(str(tmp_path / "ct"), "web")
    assert outside.read_text() == "keep"


def test_image_index():
    text = ("debian;trixie;amd64;default;1;/x\ndebian;trixie;arm64;default;1;/x\n"
            "debian;sid;amd64;cloud;1;/x\nother;a;amd64;default;1;/x\n")
    assert containers.parse_index(text) == {"debian": ["trixie"]}


CATALOG = apps.load_catalog(str(ROOT / "catalog"))


@pytest.mark.parametrize("name", CATALOG)
def test_catalog_app(name):
    app = CATALOG[name]
    compose = yaml.safe_load(app["compose"])
    keys = {s["key"] for s in app["settings"]}
    assert set(re.findall(r"\$\{(\w+)\}", app["compose"])) == keys
    assert app["port_setting"] in keys
    icons = (ROOT / "web/icons.svg").read_text()
    assert f'id="{app["icon"]}"' in icons
    for service in compose["services"].values():
        assert service["restart"] == "unless-stopped"
        assert not service.get("privileged") and "docker.sock" not in json.dumps(service)
    used = {v.split(":")[0] for s in compose["services"].values() for v in s.get("volumes", []) if v[0] not in "./"}
    assert used == set(compose.get("volumes", {}))


def test_default_ports_do_not_clash():
    ports = [s["default"] for a in CATALOG.values() for s in a["settings"] if s["type"] == "port"]
    assert len(ports) == len(set(ports))


def test_secrets_are_kept_on_redeploy():
    app = CATALOG["nextcloud"]
    first = apps.make_env(app, {})
    again = apps.make_env(app, {"settings": {"WEB_PORT": 9000, "DB_PASSWORD": "injected"}}, first)
    assert again["DB_PASSWORD"] == first["DB_PASSWORD"] and len(first["DB_PASSWORD"]) == 32
    assert again["WEB_PORT"] == "9000"


def test_env_rejects_extra_lines():
    app = {"settings": [{"key": "A", "type": "text", "label": "A"}]}
    with pytest.raises(util.ApiError):
        apps.make_env(app, {"settings": {"A": "x\nB=1"}})


def test_cloud_config_is_yaml():
    text = apps.cloud_config("ssh-ed25519 AAA", "-----BEGIN\nkey\n-----END\n", "ssh-ed25519 BBB")
    data = yaml.safe_load(text)
    assert text.startswith("#cloud-config\n")
    assert data["ssh_keys"]["ed25519_private"].count("\n") == 3 and data["ssh_pwauth"] is False


async def test_custom_app_rules(client):
    head = await sign_in(client)
    good = "services: {web: {image: nginx}}"
    for body in ({"name": "../x", "compose": good}, {"name": "x", "compose": "hello"},
                 {"name": "jellyfin", "compose": good}, {"name": "x", "compose": good, "port": 70000}):
        assert (await client.post("/api/apps/custom", json=body, headers=head)).status == 400, body


async def test_icons_used_by_the_dashboard_exist():
    script = (ROOT / "web/app.js").read_text(encoding="utf-8")
    icons = set(re.findall(r'<symbol id="([^"]+)"', (ROOT / "web/icons.svg").read_text()))
    named = set(re.findall(r'icon\("([a-z0-9-]+)"\)', script)) | set(re.findall(r'button\([^,()]+, "([a-z0-9-]+)"', script))
    assert named and named <= icons


# --- version 0.2 -------------------------------------------------------------
async def test_roles(client):
    head = await sign_in(client)
    for role in ("viewer", "operator"):
        reply = await client.post("/api/users", json={"name": role, "password": "longenough", "role": role}, headers=head)
        assert reply.status == 200
    allowed = {}
    for role in ("viewer", "operator"):
        mine = await sign_in(client, role, "longenough")
        allowed[role] = set()
        for route in client.app.router.routes():
            path = route.resource.canonical
            if not path.startswith("/api/") or path in ("/api/login", "/api/logout") or route.method == "HEAD":
                continue
            url = re.sub(r"\{[^}]*\}", "100", path.replace("{kind}", "vms"))
            reply = await client.request(route.method, url, headers=mine)
            text = await reply.text()
            if not (reply.status == 403 and "role" in text):
                allowed[role].add((route.method, path))
    changes = {role: {r for r in found if r[0] != "GET"} for role, found in allowed.items()}
    assert changes["viewer"] == {("POST", "/api/account/password"), ("POST", "/api/account/totp")}
    assert changes["operator"] - changes["viewer"] == {
        ("POST", "/api/{kind}/{id}/action"), ("POST", "/api/{kind}/{id}/snapshots"), ("POST", "/api/{kind}/{id}/backup"),
        ("POST", "/api/apps/{name}/action")}
    for hidden in ("/api/users", "/api/disks", "/api/ws/shell"):
        assert ("GET", hidden) not in allowed["operator"]
    for hidden in ("/api/ws/vnc/{id}", "/api/ws/container/{id}", "/api/apps/{name}/logs"):
        assert ("GET", hidden) in allowed["operator"] - allowed["viewer"]


def test_access_table_names_real_routes():
    real = {(r.method, r.path.replace("{kind:vms|containers}", "{kind}").replace(r"{id:\d{1,9}}", "{id}"))
            for r in server.routes}
    assert set(server.ACCESS) <= real


async def test_removed_users_are_signed_out(client):
    head = await sign_in(client)
    await client.post("/api/users", json={"name": "anna", "password": "longenough", "role": "admin"}, headers=head)
    anna = await sign_in(client, "anna", "longenough")
    assert (await client.patch("/api/users/anna", json={"role": "viewer"}, headers=head)).status == 200
    assert (await client.get("/api/overview", headers=anna)).status == 401
    anna = await sign_in(client, "anna", "longenough")
    await client.delete("/api/users/anna", headers=head)
    assert (await client.get("/api/overview", headers=anna)).status == 401
    for body in ({"name": "root"}, {"name": "Bad Name"}, {"name": "x"}):
        reply = await client.post("/api/users", json={"password": "longenough", "role": "admin", **body}, headers=head)
        assert reply.status == 400


def test_totp_matches_the_standard():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test key
    assert auth.totp(secret, 59 // 30) == "287082" and auth.totp(secret, 1111111109 // 30) == "081804"


async def test_two_factor(tmp_path):
    login = Auth(check=lambda *_: True, path=str(tmp_path / "u.json"))
    secret = login.totp_start("root")
    with pytest.raises(util.ApiError):
        login.totp_confirm("root", "000000x")
    now = int(auth.time.time() // 30)
    recovery = login.totp_confirm("root", auth.totp(secret, now))
    with pytest.raises(auth.NeedCode):
        await login.login("root", "x", "a")
    with pytest.raises(util.ApiError):  # the code that turned it on cannot be used again
        await login.login("root", "x", "a", auth.totp(secret, now))
    assert await login.login("root", "x", "a", auth.totp(secret, now + 1))
    assert await login.login("root", "x", "a", recovery[0])
    with pytest.raises(util.ApiError):
        await login.login("root", "x", "a", recovery[0])
    again = Auth(check=lambda *_: True, path=str(tmp_path / "u.json"))
    with pytest.raises(auth.NeedCode):
        await again.login("root", "x", "a")
    assert (tmp_path / "u.json").stat().st_mode & 0o77 == 0
    assert recovery[1] not in (tmp_path / "u.json").read_text()


async def test_wrong_two_factor_codes_are_limited(tmp_path):
    login = Auth(check=lambda *_: True, path=str(tmp_path / "u.json"))
    login.totp_confirm("root", auth.totp(login.totp_start("root"), int(auth.time.time() // 30)))
    states = []
    for _ in range(7):
        with pytest.raises(util.ApiError) as err:
            await login.login("root", "x", "a", "123")
        states.append(err.value.status)
    assert states == [401] * 5 + [429] * 2


def test_free_disks():
    base = {"type": "disk", "ro": False, "fstype": None, "mountpoints": [None], "size": 1 << 40, "model": "X"}
    disks = [{**base, "name": "sda", "path": "/dev/sda", "children": [{}]}, {**base, "name": "sdb", "path": "/dev/sdb"},
             {**base, "name": "sdc", "path": "/dev/sdc", "fstype": "ext4"}, {**base, "name": "sr0", "path": "/dev/sr0", "type": "rom"},
             {**base, "name": "sdd", "path": "/dev/sdd", "mountpoints": ["/x"]}]
    assert [d["path"] for d in storage.free_disks({"blockdevices": disks})] == ["/dev/sdb"]


@pytest.mark.parametrize("body", [
    {"name": "mirror", "layout": "stripe", "disks": ["/dev/sdb"]}, {"name": "-f", "layout": "stripe", "disks": ["/dev/sdb"]},
    {"name": "tank", "layout": "mirror", "disks": ["/dev/sdb"]}, {"name": "tank", "layout": "stripe", "disks": ["/dev/sda"]},
    {"name": "tank", "layout": "mirror", "disks": ["/dev/sdb", "/dev/sdb"]}, {"name": "tank", "layout": "x", "disks": ["/dev/sdb"]}])
async def test_bad_pools(body, tmp_path, monkeypatch):
    store = storage.Storages(str(tmp_path / "s.json"))

    async def disks():
        return [{"path": "/dev/sdb"}]

    monkeypatch.setattr(store, "disks", disks)
    with pytest.raises(util.ApiError):
        await store.create_pool(body)


def test_firewall_rules():
    rules = firewall.check_rules([{"protocol": "tcp", "ports": "443", "source": "10.0.0.5/8", "note": "\n} evil"},
                                  {"protocol": "udp", "ports": "50 - 60".replace(" ", ""), "source": "fd00::/8"}])
    data = {"server": {"enabled": True, "source": "10.0.0.0/8", "rules": rules},
            "guests": {"100": {"enabled": True, "rules": rules}, "101": {"enabled": False, "rules": []},
                       "102": {"enabled": True, "rules": []}}}
    text = firewall.build(data, {100: {"vm100", "vnet3"}, 101: {"vm101"}})
    assert "ip saddr 10.0.0.0/8 tcp dport 443 accept" in text and "ip6 saddr fd00::/8 udp dport 50-60 accept" in text
    assert 'oifname "vm100" jump guest100' in text and 'oifname "vnet3" jump guest100' in text
    assert "vm101" not in text and 'oifname "ct102" jump guest102' in text and "evil" not in text
    for bad in ({"protocol": "icmp", "ports": "1"}, {"protocol": "tcp", "ports": "0"}, {"protocol": "tcp", "ports": "9-1"},
                {"protocol": "tcp", "ports": "80; drop"}, {"protocol": "tcp", "ports": "80", "source": "x"}):
        with pytest.raises(util.ApiError):
            firewall.check_rules([bad])


async def test_server_firewall_cannot_lock_you_out(client):
    head = await sign_in(client)
    reply = await client.put("/api/firewall", json={"enabled": True, "source": "192.0.2.0/24", "rules": []}, headers=head)
    assert reply.status == 400 and "lock you out" in (await reply.json())["error"]
    assert (await client.put("/api/firewall", json={"enabled": True, "source": "127.0.0.0/8", "rules": []},
                             headers=head)).status == 200


def test_schedule_times():
    when = backups.datetime.datetime
    job = {"time": "02:00", "days": [0, 4]}  # Monday and Friday
    assert backups.last_due(job, when(2026, 12, 30, 12)) == when(2026, 12, 28, 2).timestamp()
    assert backups.last_due(job, when(2026, 12, 28, 1, 59)) == when(2026, 12, 25, 2).timestamp()
    assert backups.last_due(job, when(2026, 12, 28, 2, 0)) == when(2026, 12, 28, 2).timestamp()


def test_retention_keeps_other_backups():
    items = [{"guest": g, "time": t, "job": j} for g in (1, 2) for j in ("a", "b", None) for t in range(4)]
    gone = backups.to_prune(items, "a", 3)
    assert gone == [{"guest": 1, "time": 0, "job": "a"}, {"guest": 2, "time": 0, "job": "a"}]


async def test_schedule_runs_once(client):
    store = client.st.backups
    store.add_job({"guests": "all", "time": "02:00", "days": [0, 1, 2, 3, 4, 5, 6], "storage": "local", "keep": 2})
    ran = []
    store.start_job = lambda job_id: (ran.append(job_id), store._job(job_id).update(last=tomorrow.timestamp()))
    now = backups.datetime.datetime.now()
    store.tick(now)
    assert not ran  # made after today's time, so it waits for the next one
    tomorrow = (now + backups.datetime.timedelta(days=1)).replace(hour=3)
    store.tick(tomorrow)
    store.tick(tomorrow)
    assert len(ran) == 1


@pytest.mark.parametrize("body", [{"time": "24:00"}, {"days": []}, {"days": [7]}, {"keep": 0}, {"storage": "x"},
                                  {"guests": []}, {"guests": ["1"]}, {"guests": None}])
async def test_bad_schedules(client, body):
    good = {"guests": "all", "time": "02:00", "days": [1], "storage": "local", "keep": 2}
    head = await sign_in(client)
    assert (await client.post("/api/backup-jobs", json={**good, **body}, headers=head)).status == 400


async def test_ids_with_backups_are_not_reused(client, tmp_path):
    folder = pathlib.Path(client.st.storages.folder("local", "backups")) / "101-20260101T000000"
    folder.mkdir()
    (folder / "meta.json").write_text(json.dumps({"guest": 101, "kind": "vm", "guest_name": "old", "time": 1, "size": 1}))
    assert await client.st.next_id() == 102
    head = await sign_in(client)
    for name in ("../../etc", "101-20260101T000000/..", "101-20260101T000001"):
        reply = await client.post("/api/backups/restore", json={"storage": "local", "name": name}, headers=head)
        assert reply.status == 404


async def test_busy_guests_are_left_alone(client):
    head = await sign_in(client)
    client.st.vms.made[101] = {"name": "box"}
    with client.st.busy.hold(101, "backup of box"):
        for method, path in (("POST", "/action"), ("PATCH", ""), ("DELETE", ""), ("POST", "/backup")):
            assert (await client.request(method, f"/api/vms/101{path}", json={}, headers=head)).status == 409
    assert (await client.post("/api/vms/101/action", json={"action": "start"}, headers=head)).status == 200


async def test_damaged_backups_are_refused(client):
    store = client.st.backups
    folder = pathlib.Path(client.st.storages.folder("local", "backups")) / "101-20260101T000000"
    folder.mkdir()
    (folder / "disk.qcow2").write_bytes(b"x" * 1000)
    meta = {"guest": 101, "kind": "vm", "guest_name": "old", "time": 1, "size": 1, "sha256": backups.checksums(str(folder))}
    (folder / "meta.json").write_text(json.dumps(meta))
    (folder / "disk.qcow2").write_bytes(b"x" * 999)
    args = store.check_restore({"storage": "local", "name": folder.name})
    with pytest.raises(util.ApiError, match="damaged"):
        await store.restore(util.Task("t"), *args)


# --- version 0.3 -------------------------------------------------------------
def make_update(folder, version="0.4.0", key="key", name="rexeros-update"):
    if not (folder / key).exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(folder / key)], check=True)
    (folder / f"{key}.signers").write_text("rexeros-updates " + (folder / f"{key}.pub").read_text())
    body = b"#!/bin/bash\n# version: %s\necho hi\n__ARCHIVE__\n\x00\xff\n" % version.encode()
    (folder / "plain").write_bytes(body)
    (folder / "plain.sig").unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(folder / key), "-n", name, str(folder / "plain")], check=True,
                   stderr=subprocess.DEVNULL)
    first, rest = body.split(b"\n", 1)
    return b"\n".join([first, b"# signature: " + base64.b64encode((folder / "plain.sig").read_bytes()), rest])


async def test_update_signatures(tmp_path):
    good = make_update(tmp_path)
    signers, path = str(tmp_path / "key.signers"), tmp_path / "file"

    async def check(data, current="0.3.0", keys=signers):
        path.write_bytes(data)
        return await updates.verify(str(path), current, keys)

    assert await check(good) == "0.4.0"
    for current in ("0.4.0", "0.10.0"):  # no reinstalling and no going back
        with pytest.raises(util.ApiError, match="already has"):
            await check(good, current)
    unsigned = good.split(b"\n", 2)
    for bad in (good.replace(b"echo hi", b"echo ho"), good + b"x", good.replace(b"# version: 0.4.0", b"# version: 0.9.0"),
                b"\n".join([unsigned[0], unsigned[2]]), b"", make_update(tmp_path, name="other-use"),
                make_update(tmp_path, key="other")):
        with pytest.raises(util.ApiError):
            await check(bad)
    with pytest.raises(util.ApiError, match="not made by"):  # the project's real key did not sign this
        await check(good, keys=updates.SIGNERS)


def test_newest_release():
    def release(tag, **extra):
        return {"tag_name": tag, "assets": [{"name": f"rexeros-{tag[1:]}-upgrade.img", "size": 1, "url": tag}], **extra}
    rows = [release("v0.9.0"), release("v0.10.0"), release("v0.11.0", draft=True), {"tag_name": "v1.0.0", "assets": []},
            release("nightly")]
    assert updates.newest(rows, "0.3.0")["version"] == "0.10.0"
    assert updates.newest(rows, "0.10.0") is None


async def test_update_settings_hide_the_token(client, tmp_path):
    head = await sign_in(client)
    assert (await client.put("/api/updates/settings", json={"token": "bad token\n"}, headers=head)).status == 400
    secret = "github_pat_" + "a" * 40
    assert (await client.put("/api/updates/settings", json={"token": secret}, headers=head)).status == 200
    assert (tmp_path / "token").stat().st_mode & 0o77 == 0

    async def quiet():
        return False

    client.st.updates.running = client.st.updates._restart_needed = quiet
    state = await client.st.updates.status(True)
    assert state["token"] is True and secret not in json.dumps(state)
    client.st.tasks.items.append(util.Task("Backup of 100"))
    reply = await client.post("/api/updates/install", json={"what": "file"}, headers=head)
    assert reply.status == 409 and "Backup of 100" in (await reply.json())["error"]


def pci(address, cls, group, used=None, **extra):
    return {"address": address, "class": cls, "group": group, "used": used, "name": address, "id": "1:1", "driver": None,
            "reserved": False, **extra}


def test_iommu_groups():
    rows = [pci("0000:00:01.0", "060400", 1), pci("0000:01:00.0", "030000", 1), pci("0000:01:00.1", "040300", 1),
            pci("0000:02:00.0", "020000", 2, "The server's network uses it."), pci("0000:02:00.1", "020000", 2),
            pci("0000:00:1f.0", "060100", 3), pci("0000:00:1f.3", "040300", 3), pci("0000:05:00.0", "030000", None)]
    devices = {r["address"]: r for r in rows}
    assert passthrough.members(devices, "0000:01:00.0") == ["0000:01:00.0", "0000:01:00.1"]
    assert passthrough.problem(devices, "0000:01:00.0") is None
    assert "in use" in passthrough.problem(devices, "0000:02:00.1")
    assert "mainboard" in passthrough.problem(devices, "0000:00:1f.3")
    assert "IOMMU" in passthrough.problem(devices, "0000:05:00.0")


async def test_devices_for_a_vm(tmp_path, monkeypatch):
    held = {"reserved": True, "driver": "vfio-pci"}
    rows = [pci("0000:01:00.0", "030000", 1, **held), pci("0000:01:00.1", "040300", 1, **held), pci("0000:02:00.0", "020000", 2),
            pci("0000:03:00.0", "020000", 3, reserved=True, driver="igc")]
    store = passthrough.Passthrough(str(tmp_path / "c"))

    async def scan():
        return {r["address"]: r for r in rows}

    monkeypatch.setattr(store, "scan", scan)
    assert await store.for_vm(100, ["0000:01:00.1"], []) == ["0000:01:00.0", "0000:01:00.1"]
    other = [{"id": 101, "name": "gamer", "pci": ["0000:01:00.0"]}]
    for wanted, owners in ((["0000:01:00.1"], other), (["0000:02:00.0"], []), (["0000:03:00.0"], []), (["x"], []), ("x", [])):
        with pytest.raises(util.ApiError):
            await store.for_vm(100, wanted, owners)


def test_pci_devices_in_the_vm_definition():
    root = vms.ET.fromstring("<domain><devices/></domain>")
    vms.set_pci_devices(root, ["0000:0a:1f.7"])
    assert vms.pci_devices(root) == ["0000:0a:1f.7"]
    vms.set_pci_devices(root, [])
    assert vms.pci_devices(root) == []


def test_lspci_names():
    text = '0000:01:00.0 "VGA compatible controller" "NVIDIA Corporation" "TU104 [RTX 2080]" -ra1 -p00 "ASUS" "Device 1"\n'
    assert passthrough.parse_lspci(text)["0000:01:00.0"]["name"] == "NVIDIA Corporation TU104 [RTX 2080]"


async def test_download_from_github(tmp_path, monkeypatch, aiohttp_server):
    """A stand-in for GitHub: private, and it forwards downloads to another host, which must not get the token."""
    data, seen = make_update(tmp_path), []
    monkeypatch.setattr(updates, "SIGNERS", str(tmp_path / "key.signers"))
    monkeypatch.setattr(updates.verify, "__defaults__", (str(tmp_path / "key.signers"),))

    async def store(request):
        seen.append(request.headers.get("Authorization"))
        return web.Response(body=data)

    files = web.Application()
    files.router.add_get("/file", store)
    files = await aiohttp_server(files)

    async def releases(request):
        if request.headers.get("Authorization") != "Bearer " + "t" * 30:
            return web.Response(status=404)
        asset = {"name": "rexeros-0.4.0-upgrade.img", "size": len(data), "url": f"{base}/repos/{updates.REPO}/releases/assets/1"}
        return web.json_response([{"tag_name": "v0.4.0", "prerelease": True, "body": "News", "assets": [asset]}])

    async def asset(request):
        assert request.headers["Accept"] == "application/octet-stream"
        raise web.HTTPFound(f"http://localhost:{files.port}/file")

    hub = web.Application()
    hub.router.add_get("/releases", releases)
    hub.router.add_get(f"/repos/{updates.REPO}/releases/assets/1", asset)
    hub = await aiohttp_server(hub)
    base = f"http://127.0.0.1:{hub.port}"
    monkeypatch.setattr(updates, "RELEASES", f"{base}/releases")
    monkeypatch.setattr(updates, "API", base)

    async def fake_run(*argv, **_options):
        return (3 if argv[0] == "systemctl" else 0), "Inst openssl [1] (2 Debian)\nConf openssl\n"

    monkeypatch.setattr(updates, "run", fake_run)
    up = updates.Updates("0.3.0", str(tmp_path / "u.json"), str(tmp_path / "update"), str(tmp_path / "token"))
    await up.check()
    assert "private" in up.data["error"] and up.data["latest"] is None and up.data["packages"] == ["openssl"]
    up.set_token("t" * 30)
    await up.check()
    assert up.data["error"] is None and up.data["latest"]["version"] == "0.4.0"
    await up.download()
    assert (tmp_path / "update/update").read_bytes() == data and seen == [None]


def test_waiting_updates(tmp_path):
    up = updates.Updates("0.3.1", str(tmp_path / "u.json"), str(tmp_path / "update"), str(tmp_path / "token"))
    assert up.waiting() == {"version": None, "packages": 0}
    up.data.update(latest={"version": "0.3.2"}, packages=["openssl"])
    assert up.waiting() == {"version": "0.3.2", "packages": 1}
    up.data["latest"] = {"version": "0.3.1"}  # already installed
    assert up.waiting()["version"] is None
