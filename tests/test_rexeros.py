"""Tests that need no hypervisor. Run with: python3 -m pytest tests"""
import asyncio
import base64
import json
import os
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

from rexeros import apps, auth, backups, cluster, containers, demo, firewall, oldapps, passthrough, server, storage, updates, util, vms  # noqa: E402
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
        return {"hostname": "test", "cpu_id": "same"}


@pytest.fixture
async def client(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ISOS", str(tmp_path))
    monkeypatch.setattr(oldapps, "ROOT", str(tmp_path / "apps"))
    monkeypatch.setattr(apps, "LXC", str(tmp_path / "lxc"))
    fake = FakeVMs()
    login = Auth(check=lambda user, password: password == "right", path=str(tmp_path / "users.json"))
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(firewall, "RULES", str(tmp_path / "rules.nft"))

    async def nft(*_argv, **_options):
        return 0, ""

    monkeypatch.setattr(firewall, "run", nft)
    cts = FakeContainers()
    st = server.State(fake, cts, FakeSystem(), apps.Apps(cts, fake, str(ROOT / "catalog")), login, util.Tasks(),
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
        reply = await client.request(route.method.replace("*", "GET"), path, headers=HEAD)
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


def test_app_state():
    on, off = {"status": "running"}, {"status": "stopped"}
    assert apps.app_state(off, None) == "stopped" and apps.app_state(on, None) == "unknown"
    assert apps.app_state(on, ["running", "exited 0"]) == "running" and apps.app_state(on, []) == "stopped"
    assert apps.app_state(on, ["running", "restarting"]) == "partial" and apps.app_state(on, ["exited"]) == "stopped"


async def test_app_passwords_are_for_admins(client, tmp_path):
    """An app belongs to its container: listed from there, with its passwords shown to administrators only."""
    (tmp_path / "lxc/105").mkdir(parents=True)
    app = CATALOG["pihole"]
    env = apps.make_env(app, {})
    util.save_json(str(tmp_path / "lxc/105/app.json"), apps.Apps.describe(app, env))
    client.st.guests = [{"id": 105, "kind": "container", "name": "pihole", "app": "pihole", "status": "stopped", "ip": None},
                        {"id": 106, "kind": "container", "name": "plain", "app": None, "status": "stopped", "ip": None}]
    head = await sign_in(client)
    found = (await (await client.get("/api/apps", headers=head)).json())["installed"]
    assert [a["id"] for a in found] == ["105"] and found[0]["env"]["ADMIN_PASSWORD"] == env["ADMIN_PASSWORD"]
    await client.post("/api/users", json={"name": "anna", "password": "longenough", "role": "operator"}, headers=head)
    text = await (await client.get("/api/apps", headers=await sign_in(client, "anna", "longenough"))).text()
    assert env["ADMIN_PASSWORD"] not in text
    for name in ("999", "nothing", "..%2f105"):
        assert (await client.delete(f"/api/apps/{name}", headers=head)).status == 404


def test_base_is_made_again_after_a_month(tmp_path, monkeypatch):
    base = tmp_path / "base"
    monkeypatch.setattr(apps, "BASE", str(base))
    store = apps.Apps(None, None, str(ROOT / "catalog"))
    assert store.base_due()
    base.write_text("x")
    assert not store.base_due() and store.base_due(base.stat().st_mtime + 31 * 86400)
    store._again = base.stat().st_mtime + 40 * 86400  # it failed a moment ago
    assert not store.base_due(base.stat().st_mtime + 31 * 86400)


async def test_damaged_base_is_made_again(tmp_path, monkeypatch):
    """A power cut can leave half a file."""
    base, made = tmp_path / "base", []
    monkeypatch.setattr(apps, "BASE", str(base))
    store = apps.Apps(None, None, str(ROOT / "catalog"))

    async def make(_task):
        made.append(1)
        subprocess.run(["zstd", "-qf", "-o", base], input=b"x" * 100000, check=True)

    monkeypatch.setattr(store, "_make_base", make)
    task = util.Task("Install")
    await store._ensure_base(task)
    await store._ensure_base(task)
    assert len(made) == 1  # a good one is used again
    base.write_bytes(base.read_bytes()[:-5])
    await store._ensure_base(task)
    assert len(made) == 2 and "damaged" in " ".join(task.log)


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
            if (not path.startswith(("/api/", )) or path.startswith("/api/peer/") or path in ("/api/login", "/api/logout")
                    or route.method in ("HEAD", "*")):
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
    real = {(r.method, r.path.replace("{kind:vms|containers}", "{kind}").replace(r"{id:\d{1,9}}", "{id}").replace("{path:.+}", "{path}"))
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


# --- version 0.4: clusters ------------------------------------------------------
@pytest.fixture
async def pair(tmp_path, monkeypatch):
    """Two servers with their own certificates, talking over real TLS on two loopback addresses."""
    import socket
    import ssl
    from aiohttp.test_utils import TestClient, TestServer
    from aiohttp import TCPConnector
    with socket.socket() as free:
        free.bind(("127.0.0.2", 0))
        monkeypatch.setattr(cluster, "PORT", free.getsockname()[1])
    monkeypatch.setattr(storage, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(firewall, "RULES", str(tmp_path / "rules.nft"))
    monkeypatch.setattr(oldapps, "ROOT", str(tmp_path / "apps"))

    async def nft(*_argv, **_options):
        return 0, ""

    monkeypatch.setattr(firewall, "run", nft)
    made = []
    for number, name in ((2, "one"), (3, "two")):
        home = tmp_path / name
        home.mkdir()
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-subj", f"/CN={name}", "-keyout", home / "key", "-out", home / "cert"], check=True, capture_output=True)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(home / "cert", home / "key")
        fake, cts = FakeVMs(), FakeContainers()
        st = server.State(fake, cts, FakeSystem(), apps.Apps(cts, fake, str(ROOT / "catalog")),
                          Auth(check=lambda _user, password, right=name: password == right, path=str(home / "users.json")), util.Tasks(),
                          storage.Storages(str(home / "s.json")), firewall.Firewall(str(home / "f.json")), str(home / "jobs.json"),
                          None, None, cluster.Cluster(name, str(home / "cluster.json"), str(home / "cert")))
        web_server = TestServer(server.make_app(st, background=False), host=f"127.0.0.{number}", port=cluster.PORT, scheme="https")
        await web_server.start_server(ssl=context)
        client = TestClient(web_server, connector=TCPConnector(ssl=False))
        client.st, client.address = st, f"127.0.0.{number}"
        made.append(client)
    yield made
    for client in made:
        await client.st.cluster.close()
        await client.close()


async def join(one, two, head):
    found = await (await one.post("/api/cluster/look", json={"address": two.address}, headers=head)).json()
    reply = await one.post("/api/cluster/members", json={**found, "password": "two"}, headers=head)
    assert reply.status == 200, await reply.text()
    # On loopback the first server seems to come from 127.0.0.1.
    await two.st.cluster.set_address(one.st.cluster.me, one.address)
    await one.st.cluster.poll()
    await two.st.cluster.poll()
    return found


async def test_adding_a_server(pair):
    one, two = pair
    head = await sign_in(one, password="one")
    found = await (await one.post("/api/cluster/look", json={"address": f"https://{two.address}:{cluster.PORT}/"}, headers=head)).json()
    assert found["fingerprint"] == two.st.cluster.fingerprint()
    for change in ({"password": "wrong"}, {"password": "two", "fingerprint": "ab" * 32}, {"password": "two", "fingerprint": "x"}):
        reply = await one.post("/api/cluster/members", json={**found, **change}, headers=head)
        assert reply.status in (400, 502), change
        assert not one.st.cluster.data and not two.st.cluster.data
    assert (await one.post("/api/cluster/look", json={"address": one.address}, headers=head)).status == 400  # itself
    await join(one, two, head)
    a, b = one.st.cluster, two.st.cluster
    assert a.data["secret"] == b.data["secret"] and a.me != b.me and set(a.members) == set(b.members) == {a.me, b.me}
    assert a.status[b.me]["online"] and b.status[a.me]["online"] and a.label(b.me) == "test"
    assert not two.st.auth._sessions  # it signed out again
    reply = await one.post("/api/cluster/members", json={**found, "password": "two"}, headers=head)
    assert reply.status == 400  # already in it


async def test_managing_another_server(pair):
    one, two = pair
    head = await sign_in(one, password="one")
    await join(one, two, head)
    base = f"/api/nodes/{two.st.cluster.me}"
    seen = await (await one.get(f"{base}/overview", headers=head)).json()
    assert seen["user"] == "root" and seen["cluster"]["me"] == two.st.cluster.me
    made = await one.post(f"{base}/vms", json={"name": "there", "start": False}, headers=head)
    assert made.status == 200 and [v["name"] for v in two.st.vms.made.values()] == ["there"] and not one.st.vms.made
    body = b"x" * 3_000_000  # larger than a JSON request may be
    server.ISOS, before = str(two.st.storages.folder("local", "images")), server.ISOS
    try:
        assert (await one.put(f"{base}/isos/a.iso", data=body, headers=head)).status == 200
        assert (pathlib.Path(server.ISOS) / "a.iso").read_bytes() == body
    finally:
        server.ISOS = before
    # Sessions, the cluster and the servers' own calls are out of reach this way, however the path is written.
    for path in ("account/password", "cluster/leave", "logout", "peer/leave", "x/../cluster/leave", "%63luster/leave", "nodes/x/power"):
        reply = await one.post(f"{base}/{path}", json={}, headers=head)
        assert reply.status in (401, 403, 404, 502), path
    assert two.st.cluster.data and one.st.auth.user(head["Cookie"].partition("=")[2])
    # The role from the first server counts on the second.
    await one.post("/api/users", json={"name": "anna", "password": "longenough", "role": "operator"}, headers=head)
    anna = await sign_in(one, "anna", "longenough")
    assert (await one.get(f"{base}/overview", headers=anna)).status == 200
    assert (await one.post(f"{base}/vms/100/action", json={"action": "start"}, headers=anna)).status == 200
    assert (await one.post(f"{base}/vms", json={"name": "no"}, headers=anna)).status == 403
    assert (await one.get(f"{base}/users", headers=anna)).status == 403


async def test_forged_members_are_refused(pair):
    one, two = pair
    head = await sign_in(one, password="one")
    await join(one, two, head)
    a, b = one.st.cluster, two.st.cluster
    good = a.target(b.me, "/api/overview", "root", "admin")[1]["headers"]
    assert (await two.get("/api/overview", headers=good)).status == 200
    backwards = b.target(a.me, "/", "root", "admin")[1]["headers"]["X-RexerOS-Token"]
    for change in ({"X-RexerOS-Token": "0" * 64}, {"X-RexerOS-Token": backwards}, {"X-RexerOS-From": b.me}, {"X-RexerOS-From": ""}):
        assert (await two.get("/api/overview", headers={**good, **change})).status == 401, change
    for change in ({"X-RexerOS-Role": "king"}, {"X-RexerOS-User": "a b"}):
        assert (await two.get("/api/overview", headers={**good, **change})).status == 403
    assert (await two.post("/api/peer/hello", json={}, headers=await sign_in(two, password="two"))).status == 401
    assert (await two.post("/api/peer/hello", json={}, headers=good)).status == 401  # on behalf of a user


async def test_removing_a_server(pair):
    one, two = pair
    head = await sign_in(one, password="one")
    await join(one, two, head)
    a, b = one.st.cluster, two.st.cluster
    kept = a.target(b.me, "/api/overview", "root", "admin")[1]["headers"]
    reply = await one.delete(f"/api/cluster/members/{b.me}", headers=head)
    assert reply.status == 200 and (await reply.json())["told"]
    assert not a.data and not b.data and (await two.get("/api/overview", headers=kept)).status == 401
    await join(one, two, head)  # and it can come back
    # A server that was removed while off finds itself locked out.
    old = dict(b.data)
    a_id = a.me
    await one.delete(f"/api/cluster/members/{b.me}", headers=head)
    b.data = old
    await b.poll()
    assert b.status[a_id]["online"] is False


async def test_changes_spread_to_every_member(tmp_path):
    ids = ["a" * 8, "b" * 8]
    members = {n: {"name": n, "address": "10.0.0.1", "fingerprint": "f" * 64} for n in ids}
    c = cluster.Cluster("x", str(tmp_path / "c.json"))
    c.data = {"id": "1" * 16, "me": ids[0], "secret": "2" * 64, "rev": 3, "members": members}
    newer = {"id": "1" * 16, "secret": "3" * 64, "rev": 4, "members": members}
    for bad in ({**newer, "id": "9" * 16}, {**newer, "rev": 3}, {**newer, "members": {ids[1]: members[ids[1]]}}):
        await c.adopt(bad)
        assert c.data["rev"] == 3
    await c.adopt(newer)
    assert c.data["secret"] == "3" * 64 and util.load_json(str(tmp_path / "c.json"), {})["rev"] == 4
    with pytest.raises(util.ApiError):
        await c.adopt({"id": "nonsense"})
    # A member that moved to another address is found again, but only when the known one is dead.
    await c.heard_from(ids[1], "::ffff:10.0.0.9")
    assert c.members[ids[1]]["address"] == "10.0.0.1"
    c.status[ids[1]] = {"online": False}
    await c.heard_from(ids[1], "::ffff:10.0.0.9")
    assert c.members[ids[1]]["address"] == "10.0.0.9"


@pytest.mark.parametrize("text, result", [("192.168.1.5", "192.168.1.5"), (" https://192.168.1.5:8006/ ", "192.168.1.5"),
                                          ("fe80::1", "fe80::1"), ("https://[fd00::5]:8006", "fd00::5"), ("rexer-02.lan", "rexer-02.lan"),
                                          ("192.168.1.555", None), ("a/b", None), ("user@host", None), ("", None), ("-x", None)])
def test_server_addresses(text, result):
    if result:
        assert cluster.check_address(text) == result
    else:
        with pytest.raises(util.ApiError):
            cluster.check_address(text)


def test_members_pass_the_firewall():
    data = {"server": {"enabled": True, "source": "192.168.1.9/32", "rules": []}, "guests": {}}
    text = firewall.build(data, {}, ["192.168.1.51", "fd00::5"])
    assert "ip saddr 192.168.1.51 tcp dport 8006 accept" in text and "ip6 saddr fd00::5 tcp dport 8006 accept" in text


def test_portable_processor_and_moved_definition():
    spec = vms.parse_create({"name": "a", "cpu_type": "portable", "firmware": "uefi"})
    root = ET.fromstring(vms.build_xml(100, {**spec, "disk_path": "/x/100.qcow2"}))
    assert root.find("cpu").get("mode") == "custom" and len(root.findall("cpu/feature")) == len(vms.PORTABLE)
    assert root.find("os/firmware/feature").attrib == {"enabled": "no", "name": "enrolled-keys"}
    vms.set_cpu_type(root, "host")
    assert root.find("cpu").attrib == {"mode": "host-passthrough"} and not len(root.find("cpu"))
    ET.SubElement(root.find("os"), "nvram").text = "/var/lib/libvirt/qemu/nvram/100_VARS.fd"
    moved = ET.fromstring(vms.moved_xml(ET.tostring(root, encoding="unicode"), 107, "/pool/107.qcow2"))
    assert moved.find("devices/disk[@device='disk']/source").get("file") == "/pool/107.qcow2"
    assert moved.find("devices/interface/target").get("dev") == "vm107" and moved.findtext("name") == "100"
    assert moved.findtext("os/nvram").endswith("/107_VARS.fd")


async def test_a_moved_guest_keeps_its_id_when_free(client):
    st = client.st
    assert await st.next_id(105) == 105 and await st.next_id(105) != 105  # held by the first
    assert await st.next_id(100) != 100  # a container has it


async def test_images_are_unpacked_one_at_a_time(monkeypatch):
    """The store fetches Debian by itself, perhaps while somebody makes a Debian container."""
    now, most = 0, 0

    async def fake_run(*argv, **_options):
        nonlocal now, most
        assert argv[0] == "lxc-create"
        now += 1
        most = max(most, now)
        await asyncio.sleep(0.01)
        now -= 1
        return 0, ""

    monkeypatch.setattr(containers, "run", fake_run)
    await asyncio.gather(*(containers.make_from_image(n, "conf", "debian", "trixie") for n in ("app-base", 100, 101)))
    assert most == 1


async def test_page_files_have_an_address_of_their_own_in_each_version(client, tmp_path, monkeypatch):
    """Some caches keep old scripts no matter what the server says."""
    (tmp_path / "web").mkdir()
    for name in ("index.html", "app.js", "style.css", "logo.svg"):
        (tmp_path / "web" / name).write_bytes((ROOT / "web" / name).read_bytes())
    monkeypatch.setattr(server, "LIB", str(tmp_path))

    async def script():
        text = await (await client.get("/")).text()
        assert not re.search(r'"/static/[^"?]*"', text)
        return re.search(r'"(/static/app\.js\?v=[0-9a-f]+)"', text)[1]

    first = await script()
    assert first == await script()
    (tmp_path / "web/app.js").write_text("// newer")
    assert await script() != first


async def test_the_version_stays_the_same(client):
    """A page loads itself again when it changes."""
    head = {**await sign_in(client), "Sec-Fetch-Site": "same-origin"}
    seen = [(await (await client.get("/api/overview", headers=head)).json())["node"].get("version") for _ in range(3)]
    assert len(set(seen)) == 1


@pytest.mark.skipif(not os.path.isdir("/usr/share/nodejs/xterm"), reason="needs node-xterm")
def test_demo_site_can_be_built(tmp_path):
    """The build stops when the dashboard has changed in a way the demo does not know."""
    demo.build(tmp_path)
    page = (tmp_path / "index.html").read_text()
    assert '"/' not in page, "a web host may serve the site from a folder"
    assert "/* catalog */" not in (tmp_path / "static/server.js").read_text()


def test_readme_offers_this_version():
    """The download button in the README must be moved along with every release."""
    version, readme = (ROOT / "VERSION").read_text().strip(), (ROOT / "README.md").read_text("utf-8")
    assert f"/releases/download/v{version}/rexeros-{version}-amd64.iso\"" in readme
    assert set(re.findall(r"\d+\.\d+\.\d+", readme)) == {version}
