"""Sign-in, users, roles and two-factor codes.

root is the server's own account, checked with PAM. Other users exist only in RexerOS
and never get an account on the server itself.
"""
import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time

from .util import ApiError, DATA_DIR, load_json, save_json

COOKIE = "rexeros"
LIFETIME = 12 * 3600
IDLE = 2 * 3600
ROLES = ("viewer", "operator", "admin")
USER_RE = re.compile(r"[a-z][a-z0-9_-]{1,31}")
FILE = f"{DATA_DIR}/users.json"


def pam_check(user, password):
    import pam
    return pam.pam().authenticate(user, password, service="rexeros")


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=1 << 15, r=8, p=1, maxmem=1 << 26)
    return f"{salt.hex()}${key.hex()}"


def verify_password(password, stored):
    return hmac.compare_digest(hash_password(password, bytes.fromhex(stored.split("$")[0])), stored)


DUMMY = hash_password("unused")


def totp(secret, step):
    digest = hmac.digest(base64.b32decode(secret), struct.pack(">Q", step), "sha1")
    at = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def check_new_password(password):
    if not isinstance(password, str) or not 8 <= len(password) <= 200 or "\0" in password:
        raise ApiError("The password must have between 8 and 200 characters.")
    return password


class NeedCode(ApiError):
    """The password was right; a two-factor code is still missing."""


class Auth:
    def __init__(self, check=pam_check, path=FILE):
        self._check, self._path = check, path
        self._sessions, self._fails, self._pending = {}, {}, {}
        self._users = load_json(path, {})

    # --- users ----------------------------------------------------------
    def _save(self):
        save_json(self._path, self._users)

    def _entry(self, name):
        return self._users.get(name) or ({"role": "admin"} if name == "root" else None)

    def role(self, name):
        entry = self._entry(name)
        return "admin" if name == "root" else entry and entry["role"]

    def public(self):
        names = ["root"] + sorted(n for n in self._users if n != "root")
        return [{"name": n, "role": self.role(n), "totp": bool(self._entry(n).get("totp"))} for n in names]

    async def add(self, name, password, role):
        if not isinstance(name, str) or not USER_RE.fullmatch(name) or name == "root":
            raise ApiError("User names have 2 to 32 lowercase letters, numbers, dashes or underscores.")
        if name in self._users:
            raise ApiError("That user already exists.")
        if role not in ROLES:
            raise ApiError("Choose a role.")
        hashed = await asyncio.to_thread(hash_password, check_new_password(password))
        self._users[name] = {"role": role, "password": hashed}
        self._save()

    async def change(self, name, body):
        """Changes an administrator makes to somebody's account."""
        if name != "root" and name not in self._users:
            raise ApiError("There is no such user.", 404)
        if name == "root" and set(body) - {"reset_totp"}:
            raise ApiError("root's role is fixed, and its password is changed with passwd in the shell.")
        if "role" in body and body["role"] not in ROLES:
            raise ApiError("Choose a role.")
        new = None
        if "password" in body:
            new = await asyncio.to_thread(hash_password, check_new_password(body["password"]))
        entry = self._users.setdefault(name, {"role": "admin"})
        if "role" in body:
            entry["role"] = body["role"]
        if new:
            entry["password"] = new
        if body.get("reset_totp"):
            for key in ("totp", "recovery", "last_step"):
                entry.pop(key, None)
        self._save()
        self.end_sessions(name)

    def remove(self, name):
        if name == "root" or name not in self._users:
            raise ApiError("There is no such user, or it cannot be removed.", 404)
        del self._users[name]
        self._save()
        self.end_sessions(name)

    async def _password_ok(self, user, password):
        if not isinstance(user, str) or not isinstance(password, str) or "\0" in password or len(password) > 200:
            return False
        if user == "root":
            return await asyncio.to_thread(self._check, user, password)
        entry = self._users.get(user)
        good = await asyncio.to_thread(verify_password, password, entry["password"] if entry else DUMMY)
        return bool(entry) and good

    async def own_password(self, name, old, new, keep):
        if name == "root":
            raise ApiError("Change root's password with passwd in the server's shell.")
        check_new_password(new)
        if not await self._password_ok(name, old):
            raise ApiError("The current password is wrong.")
        self._users[name]["password"] = await asyncio.to_thread(hash_password, new)
        self._save()
        self.end_sessions(name, keep)

    # --- two-factor -----------------------------------------------------
    def totp_start(self, name):
        if self._entry(name).get("totp"):
            raise ApiError("Two-factor sign-in is already on.")
        secret = base64.b32encode(secrets.token_bytes(20)).decode()
        self._pending[name] = secret
        return secret

    def totp_confirm(self, name, code):
        secret = self._pending.get(name)
        step = secret and self._match(secret, code, 0)
        if not step:
            raise ApiError("That code is not right. Check that your phone's clock is correct and try again.")
        codes = [secrets.token_hex(5) for _ in range(8)]
        self._users.setdefault(name, {"role": "admin"}).update(
            totp=secret, last_step=step, recovery=[hashlib.sha256(c.encode()).hexdigest() for c in codes])
        del self._pending[name]
        self._save()
        return codes

    def totp_disable(self, name, code):
        if not self._use_code(name, code):
            raise ApiError("That code is not right.")
        for key in ("totp", "recovery", "last_step"):
            self._users[name].pop(key, None)
        self._save()

    @staticmethod
    def _match(secret, code, last):
        now = int(time.time() // 30)
        for step in (now, now - 1, now + 1):
            if step > last and hmac.compare_digest(totp(secret, step), str(code).strip().replace(" ", "")[:20].encode(
                    "ascii", "replace").decode()):
                return step
        return None

    def _use_code(self, name, code):
        """Accept a code once. Recovery codes are used up."""
        entry = self._entry(name)
        if not entry.get("totp"):
            return True
        step = self._match(entry["totp"], code, entry.get("last_step", 0))
        if step:
            entry["last_step"] = step
        else:
            hashed = hashlib.sha256(str(code).strip().lower().encode()).hexdigest()
            if hashed not in entry.get("recovery", []):
                return False
            entry["recovery"].remove(hashed)
        self._save()
        return True

    # --- sessions -------------------------------------------------------
    async def login(self, user, password, address, code=None):
        now = time.monotonic()
        self._fails = {a: [t for t in ts if now - t < 300] for a, ts in self._fails.items()
                       if any(now - t < 300 for t in ts)}
        if len(self._fails.get(address, [])) >= 5:
            raise ApiError("Too many failed sign-ins. Wait five minutes and try again.", 429)
        # Counted before the slow check so parallel guesses cannot slip past the limit.
        self._fails.setdefault(address, []).append(now)
        if not await self._password_ok(user, password):
            raise ApiError("Wrong user name or password.", 401)
        if self._entry(user).get("totp") and not code:
            self._fails.get(address, [now]).remove(now)
            raise NeedCode("Enter the code from your authenticator app.", 401)
        if not self._use_code(user, code):
            raise ApiError("Wrong two-factor code.", 401)
        self._fails.pop(address, None)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = [user, now, now]
        return token

    def user(self, token):
        entry = self._sessions.get(token or "")
        if not entry:
            return None
        now = time.monotonic()
        if now - entry[1] > LIFETIME or now - entry[2] > IDLE or not self._entry(entry[0]):
            del self._sessions[token]
            return None
        entry[2] = now
        return entry[0]

    def end_sessions(self, name, keep=None):
        self._sessions = {t: e for t, e in self._sessions.items() if e[0] != name or t == keep}

    def logout(self, token):
        self._sessions.pop(token, None)


def main():
    """rexeros-reset-2fa: turn off two-factor sign-in for a user, from the server's console."""
    import os
    import sys
    name = sys.argv[1] if len(sys.argv) == 2 else "root"
    users = load_json(FILE, {})
    if not users.get(name, {}).get("totp"):
        sys.exit(f"{name} does not use two-factor sign-in.")
    for key in ("totp", "recovery", "last_step"):
        users[name].pop(key, None)
    save_json(FILE, users)
    os.system("systemctl restart rexeros")  # the service keeps users in memory
    print(f"Two-factor sign-in is off for {name}.")


if __name__ == "__main__":
    main()
