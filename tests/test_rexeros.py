"""Tests that need no hypervisor. Run with: python3 -m pytest tests"""
import asyncio
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET

import pytest
import yaml

ROOT = pathlib.Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from rexeros import apps, containers, server, util, vms  # noqa: E402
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
    auth = Auth(check=lambda user, password: password == "right")
    st = server.State(fake, FakeContainers(), FakeSystem(), apps.Apps(fake, str(ROOT / "catalog")), auth, util.Tasks())
    # The test server has no TLS, so carry the Secure cookie by hand.
    made = await aiohttp_client(server.make_app(st, background=False))
    made.st, made.iso_dir = st, tmp_path
    return made


async def sign_in(client):
    reply = await client.post("/api/login", json={"user": "root", "password": "right"}, headers=HEAD)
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
    assert [p.name for p in client.iso_dir.iterdir()] == ["debian.iso"]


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
    conf = containers.parse_config(containers.build_config("web", 2, 512, "02:00:00:00:00:01"))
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
