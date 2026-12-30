"""Updates of RexerOS and of the Debian packages below it.

An update is one shell script with an archive behind it. Its second line is a signature over the
rest of the file, checked against the keys in update-signers, because the script runs as root.
It runs in its own systemd unit, so it survives the restart of this service.
"""
import asyncio
import base64
import os
import platform
import re
import shutil
import tempfile
import time

import aiohttp

from .util import ApiError, CONF_DIR, DATA_DIR, load_json, run, save_json

REPO = "nikolajalbrechtsen/RexerOS"
API = "https://api.github.com"
RELEASES = f"{API}/repos/{REPO}/releases?per_page=20"
FOLDER = f"{DATA_DIR}/update"
TOKEN = f"{CONF_DIR}/update-token"
SIGNERS = os.path.join(os.path.dirname(__file__), "update-signers")
UNIT = "rexeros-update"
MARK = b"# signature: "
LIMIT = 256 << 20
VERSION_RE = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_]{20,255}")


def version_key(text):
    if not isinstance(text, str) or not VERSION_RE.fullmatch(text):
        raise ApiError("This is not a valid version number.")
    return tuple(map(int, text.split(".")))


def newest(releases, current):
    """The newest release above the current version that has an update file."""
    best = None
    for release in releases:
        version = str(release.get("tag_name", "")).removeprefix("v")
        if release.get("draft") or not VERSION_RE.fullmatch(version) or version_key(version) <= version_key(current):
            continue
        asset = next((a for a in release.get("assets", []) if a["name"] == f"rexeros-{version}-upgrade.img"), None)
        if asset and (not best or version_key(version) > version_key(best["version"])):
            best = {"version": version, "notes": str(release.get("body") or "")[:4000], "size": asset["size"],
                    "url": asset["url"]}
    return best


async def verify(path, current, signers=SIGNERS):
    """Check who made an update file and that it is newer. Returns its version."""
    with open(path, "rb") as handle:
        first, second = handle.readline(200), handle.readline(4000)
        if not first.startswith(b"#!") or not second.startswith(MARK):
            raise ApiError("This is not a signed RexerOS update file.")
        with tempfile.TemporaryDirectory() as work:
            try:
                signature = base64.b64decode(second[len(MARK):].strip(), validate=True)
            except ValueError:
                raise ApiError("The update's signature is damaged.") from None
            with open(f"{work}/sig", "wb") as out:
                out.write(signature)
            with open(f"{work}/data", "wb") as out:
                out.write(first)
                await asyncio.to_thread(shutil.copyfileobj, handle, out)
            with open(f"{work}/data", "rb") as data:
                proc = await asyncio.create_subprocess_exec(
                    "ssh-keygen", "-Y", "verify", "-f", signers, "-I", "rexeros-updates", "-n", "rexeros-update",
                    "-s", f"{work}/sig", stdin=data, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                if await proc.wait():
                    raise ApiError("The update was not made by the RexerOS project, or it is damaged. Nothing was installed.")
            with open(f"{work}/data", "rb") as data:
                data.readline()
                match = re.fullmatch(rb"# version: ([\d.]+)\n", data.readline(100))
    version = match[1].decode() if match else ""
    if version_key(version) <= version_key(current):
        raise ApiError(f"This update is version {version}, and the server already has {current}.")
    return version


class Updates:
    def __init__(self, current, path=f"{DATA_DIR}/updates.json", folder=FOLDER, token=TOKEN):
        self.current, self._path, self._folder, self._token = current, path, folder, token
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.data = {"auto": True, "checked": 0, "latest": None, "packages": [], "error": None, "denied": False,
                     **load_json(path, {})}
        self._lock = asyncio.Lock()
        self._again = 0

    def _save(self):
        save_json(self._path, self.data)

    def _read_token(self):
        try:
            with open(self._token, encoding="ascii") as handle:
                return handle.read().strip()
        except FileNotFoundError:
            return None

    def set_token(self, token):
        """A read-only GitHub token, needed only while the project is private. It is never shown again."""
        if token and (not isinstance(token, str) or not TOKEN_RE.fullmatch(token)):
            raise ApiError("This does not look like a GitHub token.")
        if token:
            fd = os.open(self._token, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(token)
        elif os.path.exists(self._token):
            os.unlink(self._token)

    def set_auto(self, value):
        self.data["auto"] = bool(value)
        self._save()

    def _headers(self, accept):
        token = self._read_token()
        return {"Accept": accept, "User-Agent": "RexerOS", **({"Authorization": f"Bearer {token}"} if token else {})}

    # --- looking for updates ----------------------------------------------
    async def check(self):
        async with self._lock:
            errors, denied = [], False
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
                    async with http.get(RELEASES, headers=self._headers("application/vnd.github+json")) as reply:
                        if reply.status in (401, 403, 404):
                            denied = True
                            errors.append("GitHub did not accept the access token. It may have expired, or it is not for the "
                                          "RexerOS repository." if self._read_token() else
                                          "GitHub did not show the releases. The project is private, so add an access "
                                          "token, or install an update file.")
                        else:
                            reply.raise_for_status()
                            self.data["latest"] = newest(await reply.json(), self.current)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                errors.append("GitHub could not be reached.")
            try:
                if not await self.running():
                    await run("apt-get", "update", "-q", timeout=300)
                    _, out = await run("apt-get", "-s", "-q", "--with-new-pkgs", "upgrade", timeout=120)
                    self.data["packages"] = sorted(re.findall(r"^Inst (\S+)", out, re.M))
            except ApiError as err:
                errors.append(f"The package lists could not be updated: {err.message[-200:]}")
            self.data.update(checked=time.time(), error=" ".join(errors) or None, denied=denied)
            self._save()

    async def tick(self):
        """Look once a day, if that is on. Nothing is installed without the administrator."""
        now = time.time()
        if self.data["auto"] and now - self.data["checked"] > 86400 and now > self._again and not self._lock.locked():
            self._again = now + 3600
            await self.check()

    # --- state --------------------------------------------------------------
    async def running(self):
        code, _ = await run("systemctl", "is-active", "-q", UNIT, check=False)
        return code == 0

    async def _restart_needed(self):
        """Is a newer kernel installed than the one in use?"""
        code, out = await run("sh", "-c", "linux-version list | linux-version sort | tail -n 1", check=False)
        return code == 0 and bool(out.strip()) and out.strip() != platform.release()

    def _latest(self):
        latest = self.data["latest"]
        return latest if latest and version_key(latest["version"]) > version_key(self.current) else None

    def waiting(self):
        """What the menu shows on every page."""
        latest = self._latest()
        return {"version": latest and latest["version"], "packages": len(self.data["packages"])}

    async def status(self, admin):
        latest = self._latest()
        result = {"version": self.current, "auto": self.data["auto"], "checked": self.data["checked"],
                  "latest": latest and {k: latest[k] for k in ("version", "notes", "size")},
                  "packages": self.data["packages"], "error": self.data["error"],
                  "denied": self.data["denied"], "token": bool(self._read_token()),
                  "checking": self._lock.locked(), "running": await self.running(),
                  "restart": await self._restart_needed(), "log": [], "result": None}
        if admin:
            try:
                with open(f"{self._folder}/log", encoding="utf-8", errors="replace") as handle:
                    result["log"] = handle.read()[-6000:].splitlines()[-30:]
                with open(f"{self._folder}/result", encoding="ascii") as handle:
                    result["result"] = handle.read().strip() == "0"
            except FileNotFoundError:
                pass
        return result

    # --- installing -----------------------------------------------------------
    async def _start(self, *command):
        if await self.running():
            raise ApiError("An update is already running.", 409)
        for name in ("log", "result"):
            if os.path.exists(f"{self._folder}/{name}"):
                os.unlink(f"{self._folder}/{name}")
        await run("systemd-run", "-q", "--collect", f"--unit={UNIT}", "--setenv=HOME=/root", "--setenv=LC_ALL=C.UTF-8",
                  "--setenv=DEBIAN_FRONTEND=noninteractive",
                  "sh", "-c", 'cd /; folder=$1; shift; "$@" >"$folder/log" 2>&1; echo $? >"$folder/result.new"; '
                  'mv "$folder/result.new" "$folder/result"', "sh", self._folder, *command)

    async def receive(self, chunks):
        """Store an uploaded or downloaded update file, and check it."""
        os.makedirs(self._folder, mode=0o700, exist_ok=True)
        if self._lock.locked() or await self.running():
            raise ApiError("Wait until the present check or update is finished.", 409)
        async with self._lock:
            part, total = f"{self._folder}/new.part", 0
            try:
                with open(part, "wb") as handle:
                    async for chunk in chunks:
                        total += len(chunk)
                        if total > LIMIT:
                            raise ApiError("This file is too large to be an update.")
                        await asyncio.to_thread(handle.write, chunk)
                version = await verify(part, self.current)
                os.replace(part, f"{self._folder}/update")
                return version
            finally:
                if os.path.exists(part):
                    os.unlink(part)

    async def download(self):
        latest = self.data["latest"]
        if not latest:
            raise ApiError("There is no newer version.")
        if not latest["url"].startswith(f"{API}/repos/{REPO}/releases/assets/"):
            raise ApiError("The update has an unexpected address.")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1800, sock_read=60)) as http:
                async with http.get(latest["url"], headers=self._headers("application/octet-stream")) as reply:
                    reply.raise_for_status()
                    version = await self.receive(reply.content.iter_chunked(1 << 20))
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise ApiError(f"The download failed: {type(err).__name__}") from None
        if version != latest["version"]:
            raise ApiError("The downloaded file has another version than announced.")

    async def install(self):
        path = f"{self._folder}/update"
        if not os.path.exists(path):
            raise ApiError("There is no update file to install.")
        await verify(path, self.current)
        await self._start("bash", path)

    async def install_packages(self):
        os.makedirs(self._folder, mode=0o700, exist_ok=True)
        await self._start("apt-get", "-y", "-q", "--with-new-pkgs", "-o", "Dpkg::Options::=--force-confold",
                          "-o", "Dpkg::Use-Pty=0", "upgrade")
        self.data.update(packages=[], checked=0)  # look again afterwards
        self._again = time.time() + 600
        self._save()
