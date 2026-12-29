"""Sign-in with the server's own accounts (PAM) and short-lived sessions."""
import asyncio
import secrets
import time

from .util import ApiError

COOKIE = "rexeros"
LIFETIME = 12 * 3600
IDLE = 2 * 3600


def pam_check(user, password):
    import pam
    return pam.pam().authenticate(user, password, service="rexeros")


class Auth:
    # The API can do anything on the server, so only root may use it for now.
    allowed = ("root",)

    def __init__(self, check=pam_check):
        self._check = check
        self._sessions = {}
        self._fails = {}

    async def login(self, user, password, address):
        now = time.monotonic()
        self._fails = {a: [t for t in ts if now - t < 300] for a, ts in self._fails.items()
                       if any(now - t < 300 for t in ts)}
        if len(self._fails.get(address, [])) >= 5:
            raise ApiError("Too many failed sign-ins. Wait five minutes and try again.", 429)
        # Counted before the slow check so parallel guesses cannot slip past the limit.
        self._fails.setdefault(address, []).append(now)
        good = (isinstance(user, str) and isinstance(password, str) and "\0" not in password
                and user in self.allowed and await asyncio.to_thread(self._check, user, password))
        if not good:
            raise ApiError("Wrong user name or password.", 401)
        self._fails.pop(address, None)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = [user, now, now]
        return token

    def user(self, token):
        entry = self._sessions.get(token or "")
        if not entry:
            return None
        now = time.monotonic()
        if now - entry[1] > LIFETIME or now - entry[2] > IDLE:
            del self._sessions[token]
            return None
        entry[2] = now
        return entry[0]

    def logout(self, token):
        self._sessions.pop(token, None)
