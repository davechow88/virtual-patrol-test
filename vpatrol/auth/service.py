"""Logins and roles for the console.

- Passwords: scrypt (standard library), random salt, constant-time compare. Minimum 10 characters.
- Sessions: random token in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is stored. Every
  state-changing request must also carry the session's CSRF token (header X-VP-CSRF).
- First admin: no default password. While no user exists a one-time setup code is printed in the
  server log; whoever can read the log (the person running the server) can create the admin.
- Roles: operator (watch, run a patrol now, acknowledge) and admin (everything, incl. users).
- Failed logins are throttled and audit-logged (never with the password).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any

from vpatrol.store.db import Store

log = logging.getLogger("auth")

ROLES = ("operator", "admin")
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
MIN_PASSWORD, MAX_PASSWORD = 10, 128
SESSION_HOURS = 12.0
COOKIE = "vp_session"
_N, _R, _P = 2 ** 14, 8, 1


class AuthError(Exception):
    def __init__(self, status: int, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.message, self.retry_after = status, message, retry_after


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, dk = stored.split("$")
        calc = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


_dummy_hash: str | None = None


def _burn_time(password: str) -> None:
    """Unknown user: spend the same time as a real check so response time does not reveal valid names."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("not-a-real-password")
    verify_password(password, _dummy_hash)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Throttle:
    """At most `limit` failures per `window_s` per key; then refuse until the oldest ages out."""

    def __init__(self, limit: int, window_s: float):
        self.limit, self.window_s = limit, window_s
        self._fails: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float] | None:
        q = self._fails.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window_s:
            q.popleft()
        if not q:
            del self._fails[key]
            return None
        return q

    def hit(self, key: str) -> int:
        """Count an attempt BEFORE the password is checked (so parallel guesses cannot all slip through).
        Returns 0 if allowed (and recorded), else the seconds to wait (nothing is recorded)."""
        now = time.time()
        with self._lock:
            q = self._prune(key, now)
            if q is not None and len(q) >= self.limit:
                return int(self.window_s - (now - q[0])) + 1
            self._fails[key].append(now)
            return 0

    def forgive(self, key: str) -> None:
        """Take back the most recent recorded attempt (it turned out to be a success)."""
        with self._lock:
            q = self._fails.get(key)
            if q:
                q.pop()
                if not q:
                    del self._fails[key]

    def clear(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


RESERVED = {"system", "patrol", "lab", "operator", "admin", "administrator", "root", "setup"}  # audit actor names


def check_username(name: str) -> str:
    n = name.strip().lower()
    if n in RESERVED:
        raise AuthError(422, "that username is reserved")
    if not USERNAME.match(n):
        raise AuthError(422, "username must be 3-32 characters: letters, digits, dot, dash or underscore")
    return n


def check_password(password: str, username: str) -> None:
    if not (MIN_PASSWORD <= len(password) <= MAX_PASSWORD):
        raise AuthError(422, f"password must be {MIN_PASSWORD}-{MAX_PASSWORD} characters")
    if password.lower() == username.lower():
        raise AuthError(422, "password must not be the username")


class AuthService:
    def __init__(self, store: Store, session_hours: float = SESSION_HOURS, secure_cookie: bool = False):
        self.store = store
        self.session_s = session_hours * 3600
        self.secure_cookie = secure_cookie
        self.login_throttle = Throttle(5, 300)     # per ip + username
        self.ip_throttle = Throttle(30, 300)       # per ip, whatever the username
        self.setup_throttle = Throttle(5, 300)
        self._setup_code: str | None = None
        if store.user_count() == 0:
            self._setup_code = secrets.token_urlsafe(9)
            log.warning("FIRST-TIME SETUP: no users yet. Open the console and create the admin account with "
                        "this one-time setup code: %s", self._setup_code)

    # ---- helpers ------------------------------------------------------------------------------
    def needs_setup(self) -> bool:
        return self._setup_code is not None and self.store.user_count() == 0

    def _new_session(self, username: str) -> tuple[str, str]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.store.create_session(token_hash(token), username, csrf, time.time() + self.session_s)
        return token, csrf

    def session_for(self, token: str | None) -> dict[str, Any] | None:
        if not token or len(token) > 200:
            return None
        s = self.store.get_session(token_hash(token))
        return {**s, "token_hash": token_hash(token)} if s else None

    # ---- first admin ----------------------------------------------------------------------------
    def setup(self, username: str, password: str, code: str, ip: str) -> tuple[str, dict[str, Any]]:
        wait = self.setup_throttle.hit(ip)
        if wait:
            raise AuthError(429, "too many attempts, wait a few minutes", wait)
        if not self.needs_setup():
            raise AuthError(409, "setup is already done")
        assert self._setup_code is not None
        if not hmac.compare_digest(code.strip().encode(), self._setup_code.encode()):
            self.store.audit("system", "setup_failed", {})
            raise AuthError(403, "wrong setup code (see the server log)")
        name = check_username(username)
        check_password(password, name)
        if not self.store.create_user(name, hash_password(password), "admin", only_if_none=True):
            raise AuthError(409, "setup is already done")
        self._setup_code = None
        self.setup_throttle.clear(ip)
        self.store.audit(name, "user_created", {"user": name, "role": "admin", "by": "setup"})
        self.store.audit(name, "setup_completed", {})
        token, csrf = self._new_session(name)
        self.store.audit(name, "login", {})
        return token, {"username": name, "role": "admin", "csrf": csrf}

    # ---- login / logout ---------------------------------------------------------------------------
    def login(self, username: str, password: str, ip: str) -> tuple[str, dict[str, Any]]:
        name = username.strip().lower()[:64]
        key = f"{ip}|{name}"
        wait = self.login_throttle.hit(key)
        if wait:
            raise AuthError(429, "too many failed attempts, wait a few minutes", wait)
        wait = self.ip_throttle.hit(ip)
        if wait:
            self.login_throttle.forgive(key)
            raise AuthError(429, "too many failed attempts, wait a few minutes", wait)
        user = self.store.get_user(name)
        ok = False
        if user is None:
            _burn_time(password)
        else:
            ok = verify_password(password, user["pw_hash"]) and not user["disabled"]
        if not ok:
            # only a name that exists is written down: a password typed into the username box must not reach the log
            self.store.audit("system", "login_failed", {"user": name if user is not None else "(unknown user)"})
            raise AuthError(401, "wrong username or password")
        self.login_throttle.clear(key)
        self.ip_throttle.forgive(ip)
        token, csrf = self._new_session(name)
        self.store.audit(name, "login", {})
        return token, {"username": name, "role": user["role"], "csrf": csrf}  # type: ignore[index]

    def logout(self, sess: dict[str, Any]) -> None:
        self.store.delete_session(sess["token_hash"])
        self.store.audit(sess["username"], "logout", {})

    # ---- own password -----------------------------------------------------------------------------
    def change_own_password(self, sess: dict[str, Any], current: str, new: str, ip: str) -> None:
        key = f"{ip}|{sess['username']}"
        wait = self.login_throttle.hit(key)
        if wait:
            raise AuthError(429, "too many failed attempts, wait a few minutes", wait)
        user = self.store.get_user(sess["username"])
        if user is None or not verify_password(current, user["pw_hash"]):
            raise AuthError(403, "current password is wrong")
        self.login_throttle.clear(key)
        check_password(new, sess["username"])
        self.store.set_user_password(sess["username"], hash_password(new), keep_session=sess["token_hash"])
        self.store.audit(sess["username"], "password_changed", {})

    # ---- admin: users ---------------------------------------------------------------------------------
    def create_user(self, actor: str, username: str, password: str, role: str) -> dict[str, Any]:
        if role not in ROLES:
            raise AuthError(422, "role must be operator or admin")
        name = check_username(username)
        check_password(password, name)
        if not self.store.create_user(name, hash_password(password), role):
            raise AuthError(409, "that username is taken")
        self.store.audit(actor, "user_created", {"user": name, "role": role})
        return {"username": name, "role": role}

    def set_disabled(self, actor: str, username: str, disabled: bool) -> None:
        user = self.store.get_user(username)
        if user is None:
            raise AuthError(404, "no such user")
        if disabled and user["username"] == actor:
            raise AuthError(409, "you cannot disable yourself")
        if self.store.set_user_disabled(username, disabled) == "last_admin":
            raise AuthError(409, "cannot disable the last active admin")
        self.store.audit(actor, "user_disabled" if disabled else "user_enabled", {"user": username})

    def reset_password(self, actor: str, username: str, new: str, keep_session: str | None = None) -> None:
        if self.store.get_user(username) is None:
            raise AuthError(404, "no such user")
        check_password(new, username)
        # ends all of that user's other sessions
        self.store.set_user_password(username, hash_password(new), keep_session=keep_session)
        self.store.audit(actor, "password_reset", {"user": username})
