"""Several RexerOS servers managed from any one of their dashboards.

Every member knows the others by address and certificate fingerprint, and all share one secret.
Connections go to the ordinary port 8006: the pinned certificate proves who answers, a token made
from the secret proves who asks. Members trust each other completely, so an administrator of one
is an administrator of all.
"""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import ssl

import aiohttp

from .util import ApiError, CONF_DIR, DATA_DIR, load_json, save_json

FILE = f"{DATA_DIR}/cluster.json"
CERT = f"{CONF_DIR}/tls/cert.pem"
PORT = 8006
HEX = re.compile(r"[0-9a-f]+")
HOST_RE = re.compile(r"(?!-)[A-Za-z0-9-]{1,63}(\.(?!-)[A-Za-z0-9-]{1,63})*")
log = logging.getLogger("rexeros")


def check_address(value):
    """An address or host name; a pasted dashboard address works too."""
    value = str(value or "").strip()
    value = re.sub(r"^https?://", "", value).rstrip("/")
    value = re.sub(rf":{PORT}$", "", value).strip("[]") if value.count(":") < 2 or "]" in value else value
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if len(value) > 253 or not HOST_RE.fullmatch(value) or re.fullmatch(r"[0-9.]+", value):
            raise ApiError("Enter the server's address, such as 192.168.1.51.") from None
        return value


def plain(address):
    """How a connection's address is written elsewhere: without a zone, and IPv4 as IPv4."""
    address = ipaddress.ip_address((address or "0.0.0.0").partition("%")[0])
    return str(getattr(address, "ipv4_mapped", None) or address)


def fingerprint(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def readable(print_):
    """The part of a fingerprint that people compare: 128 bits in groups of four."""
    return " ".join(print_[i:i + 4] for i in range(0, 32, 4)).upper()


def check_state(data):
    """A cluster description from another server."""
    def is_hex(value, length):
        return isinstance(value, str) and len(value) == length and HEX.fullmatch(value)
    good = (isinstance(data, dict) and is_hex(data.get("id"), 16) and is_hex(data.get("secret"), 64)
            and type(data.get("rev")) is int and isinstance(data.get("members"), dict) and len(data["members"]) <= 64
            and all(is_hex(n, 8) and isinstance(m, dict) and is_hex(m.get("fingerprint"), 64)
                    and isinstance(m.get("name"), str) and isinstance(m.get("address"), str)
                    for n, m in data["members"].items()))
    if not good:
        raise ApiError("The cluster's description was not understood. Install the same RexerOS version on both servers.")
    return {"id": data["id"], "secret": data["secret"], "rev": data["rev"], "members": {
        n: {"name": m["name"][:64], "address": check_address(m["address"]) if m["address"] else "",
            "fingerprint": m["fingerprint"]} for n, m in data["members"].items()}}


class Cluster:
    def __init__(self, name, path=FILE, cert=CERT):
        self.name, self._path, self._cert = name, path, cert
        self.data = load_json(path, {})
        self.status = {}  # what each other member last said about itself
        self.changed = None  # called after members or their addresses changed
        self._http = None
        self._lock = asyncio.Lock()

    @property
    def me(self):
        return self.data.get("me")

    @property
    def members(self):
        return self.data.get("members", {})

    def others(self):
        return [n for n in self.members if n != self.me]

    def fingerprint(self):
        with open(self._cert, encoding="ascii") as handle:
            return fingerprint(handle.read())

    def label(self, node):
        return self.status.get(node, {}).get("name") or self.members.get(node, {}).get("name") or "that server"

    async def _set(self, data):
        self.data = data
        save_json(self._path, data)
        self.status = {n: s for n, s in self.status.items() if n in self.others()}
        if self.changed:
            await self.changed()

    # --- talking to members -----------------------------------------------
    def http(self):
        if self._http is None:
            self._http = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(
                total=None, sock_connect=6), auto_decompress=False)
        return self._http

    async def close(self):
        if self._http:
            await self._http.close()

    @staticmethod
    def _token(secret, sender, receiver):
        return hmac.new(bytes.fromhex(secret), f"{sender}>{receiver}".encode(), "sha256").hexdigest()

    def sender(self, headers):
        """Which member sent this request, or None."""
        node, token = headers.get("X-RexerOS-From", ""), headers.get("X-RexerOS-Token", "")
        if node not in self.others():
            return None
        good = hmac.compare_digest(self._token(self.data["secret"], node, self.me).encode(), token.encode("utf-8", "replace"))
        return node if good else None

    def target(self, node, path, user=None, role=None):
        """Address and connection options for a request to a member, as one of our users or as ourselves."""
        member = self.members.get(node)
        if not member or node == self.me:
            raise ApiError("There is no such server in this cluster.", 502)
        headers = {"X-RexerOS": "1", "X-RexerOS-From": self.me,
                   "X-RexerOS-Token": self._token(self.data["secret"], self.me, node)}
        if user:
            headers |= {"X-RexerOS-User": user, "X-RexerOS-Role": role}
        return self._url(member["address"], path), {"headers": headers, "allow_redirects": False,
                                                    "ssl": aiohttp.Fingerprint(bytes.fromhex(member["fingerprint"]))}

    @staticmethod
    def _url(address, path):
        from yarl import URL
        return URL(f"https://{f'[{address}]' if ':' in address else address}:{PORT}{path}", encoded=True)

    def trouble(self, node, err):
        if isinstance(err, aiohttp.ServerFingerprintMismatch):
            return ApiError(f"{self.label(node)} shows another certificate than before. If it was installed again, "
                            "remove it from the cluster and add it once more.", 502)
        return ApiError(f"{self.label(node)} is not answering.", 502)

    async def call(self, node, method, path, body=None, timeout=20):
        """Ask a member something as this server. Returns its JSON reply."""
        url, options = self.target(node, path)
        try:
            async with self.http().request(method, url, json=body, **options,
                                           timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=6)) as reply:
                data = await reply.json()
                if reply.status == 401:
                    raise ApiError(f"{self.label(node)} no longer accepts this server. Remove it from the cluster and add "
                                   "it again.", 502)
                if reply.status >= 400:
                    raise ApiError(f"{self.label(node)}: {data.get('error', reply.status)}", reply.status)
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise self.trouble(node, err) from None

    async def _greet(self, node):
        try:
            reply = await self.call(node, "POST", "/api/peer/hello", {"rev": self.data["rev"]}, 8)
        except ApiError as err:
            self.status[node] = {**self.status.get(node, {}), "online": False, "error": err.message}
            return None
        self.status[node] = {**reply["about"], "online": True, "error": None}
        return reply.get("state")

    async def poll(self):
        """Ask every member how it is, and take over changes made elsewhere."""
        if not self.data:
            return
        newest = max((s for s in await asyncio.gather(*map(self._greet, self.others())) if s),
                     key=lambda s: s.get("rev", 0), default=None)
        if newest:
            await self.adopt(newest)

    async def adopt(self, state):
        state = check_state(state)
        if self.data and state["id"] == self.data["id"] and state["rev"] > self.data["rev"] and self.me in state["members"]:
            await self._set({**state, "me": self.me})

    async def heard_from(self, node, address):
        """A member that cannot be reached at its known address, but asks from another one, has moved."""
        address = plain(address)
        if self.status.get(node, {}).get("online") is False and self.members[node]["address"] != address:
            log.info("%s now has the address %s", self.label(node), address)
            await self.set_address(node, address)

    def answer(self, rev, about):
        newer = self.data["rev"] > rev
        return {"about": about, **({"state": {k: self.data[k] for k in ("id", "secret", "rev", "members")}} if newer else {})}

    async def set_address(self, node, address):
        if node not in self.others():
            raise ApiError("There is no such server in this cluster.", 404)
        members = {**self.members, node: {**self.members[node], "address": check_address(address)}}
        await self._set({**self.data, "members": members})

    # --- what the dashboard shows --------------------------------------------
    def public(self):
        if not self.data:
            return None
        return {"me": self.me, "members": [
            {"id": n, "address": m["address"], "me": n == self.me, "name": self.name if n == self.me else self.label(n),
             **({} if n == self.me else {k: self.status.get(n, {}).get(k) for k in ("online", "error", "version", "node", "guests",
                                                                                   "storages")})}
            for n, m in self.members.items()]}

    def guest_ids(self):
        return {g["id"] for s in self.status.values() for g in s.get("guests") or []}

    # --- joining and leaving --------------------------------------------------
    async def look(self, address):
        address = check_address(address)
        try:
            pem = await asyncio.to_thread(ssl.get_server_certificate, (address, PORT), timeout=8)
        except (OSError, ValueError):
            raise ApiError(f"No server answers at {address} on port {PORT}.") from None
        found = fingerprint(pem)
        if found == self.fingerprint():
            raise ApiError("That is this server.")
        return {"address": address, "fingerprint": found, "readable": readable(found)}

    async def add(self, body):
        """Sign in to another server once, as root, and give it the cluster's description."""
        address, print_ = check_address(body.get("address")), str(body.get("fingerprint"))
        if len(print_) != 64 or not HEX.fullmatch(print_):
            raise ApiError("Look the server up first.")
        async with self._lock:
            await self.poll()
            if any(m["fingerprint"] == print_ for m in self.members.values()):
                raise ApiError("That server is already in this cluster.")
            node = secrets.token_hex(4)
            state = json.loads(json.dumps(self.data)) or {"id": secrets.token_hex(8), "me": secrets.token_hex(4),
                                                          "secret": secrets.token_hex(32), "rev": 0, "members": {}}
            state["members"].setdefault(state["me"], {"address": "", "fingerprint": self.fingerprint()})["name"] = self.name
            state["members"][node] = {"name": address, "address": address, "fingerprint": print_}
            state["rev"] += 1
            options = {"headers": {"X-RexerOS": "1"}, "ssl": aiohttp.Fingerprint(bytes.fromhex(print_)),
                       "timeout": aiohttp.ClientTimeout(total=30, sock_connect=6), "allow_redirects": False}

            async def ask(path, data, cookie=None):
                headers = {**options["headers"], **({"Cookie": cookie} if cookie else {})}
                async with self.http().post(self._url(address, path), json=data, **{**options, "headers": headers}) as reply:
                    answer = await reply.json()
                    if reply.status == 404:
                        raise ApiError(f"Update RexerOS on {address} first. It is too old for clusters.")
                    if reply.status >= 400:
                        # 401 would sign the user out of this dashboard.
                        err = ApiError(f"{address}: {answer.get('error', reply.status)}")
                        err.need_code = answer.get("need_code")
                        raise err
                    return answer, reply.cookies

            try:
                _, cookies = await ask("/api/login", {"user": "root", "password": body.get("password"), "code": body.get("code")})
                cookie = "; ".join(f"{k}={v.value}" for k, v in cookies.items())
                try:
                    answer, _ = await ask("/api/cluster/join", {k: state[k] for k in ("id", "secret", "rev", "members")}
                                          | {"you": node, "from": state["me"]}, cookie)
                finally:
                    await ask("/api/logout", {}, cookie)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                raise ApiError(f"{address} stopped answering, or shows another certificate than before.", 502) from None
            state["members"][node]["name"] = str(answer["name"])[:64]
            if not state["members"][state["me"]]["address"]:
                state["members"][state["me"]]["address"] = check_address(answer["address"])
            await self._set(state)
            await self.poll()

    async def join(self, body, remote):
        if self.data:
            raise ApiError("This server is already in a cluster. Remove it from that one first.", 409)
        state, me, sender = check_state(body), body.get("you"), body.get("from")
        if me not in state["members"] or sender not in state["members"] or me == sender:
            raise ApiError("The cluster's description was not understood.")
        state["members"][me].update(name=self.name, fingerprint=self.fingerprint())
        state["members"][sender]["address"] = state["members"][sender]["address"] or plain(remote)
        await self._set({**state, "me": me})
        return {"name": self.name, "address": plain(remote)}

    async def remove(self, node):
        """Take a server out. The others get a new secret, so all of them must be there."""
        async with self._lock:
            if node not in self.others():
                raise ApiError("There is no such server in this cluster.", 404)
            await self.poll()
            rest = [n for n in self.others() if n != node]
            away = [self.label(n) for n in rest if not self.status[n]["online"]]
            if away:
                raise ApiError(f"Every other server must be online for this, but {', '.join(away)} is not.", 409)
            name = self.label(node)
            state = {"id": self.data["id"], "secret": secrets.token_hex(32), "rev": self.data["rev"] + 1,
                     "members": {n: m for n, m in self.members.items() if n != node}}
            told = True
            try:
                await self.call(node, "POST", "/api/peer/leave", {})
            except ApiError:
                told = False
            missed = []
            for other in rest:
                try:
                    await self.call(other, "POST", "/api/peer/state", state)
                except ApiError:
                    missed.append(self.label(other))
            await self._set({**state, "me": self.me} if rest else {})
            if missed:
                raise ApiError(f"{name} was removed, but {', '.join(missed)} did not hear of it. Remove and add it again.", 502)
            return told

    async def leave(self):
        """Forget the cluster on this server only."""
        await self._set({})


def write_issue(cert=CERT, folder="/run/issue.d"):
    """Show the fingerprint on the server's own screen, where nobody in the network can forge it."""
    with open(cert, encoding="ascii") as handle:
        text = readable(fingerprint(handle.read()))
    os.makedirs(folder, exist_ok=True)
    with open(f"{folder}/rexeros.issue", "w", encoding="ascii") as handle:
        handle.write(f"Certificate fingerprint:\n  {text}\n\n")
