"""Web security primitives, standard library only: password hashing, signed sessions, CSRF, the login
rate limit, the Host allow-list and the bind-address rule.

- Password: `scrypt$n$r$p$salt$hash` in .env as WEB_PASSWORD_HASH (made by `applypilot web-password`).
- Session: a cookie `payload.signature` (HMAC-SHA256 with SESSION_SECRET), HttpOnly, SameSite=Strict, Secure
  by default; it carries an expiry and the CSRF token. Nothing else is trusted from the client.
- CSRF: every POST must send the session's token (form field `csrf` or header `X-CSRF-Token`).
- Rate limit: failed logins per client, and in total, inside a window; then 429 until the window passes.
- Hosts: only the names and addresses this app is meant to be reached at (blocks DNS rebinding).
- Bind: loopback and the Tailscale CGNAT range 100.64.0.0/10 only; 0.0.0.0, :: and LAN addresses are refused.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
MIN_SECRET_CHARS = 32


class SecurityError(ValueError):
    pass


# ---- password ------------------------------------------------------------------------------------


def hash_password(password: str, salt: bytes | None = None) -> str:
    if len(password) < 12:
        raise SecurityError("use a password of at least 12 characters")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=2**26
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check. Any malformed hash is simply a failed login, never an exception."""
    try:
        scheme, n, r, p, salt, want = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=2**26,
        )
        return hmac.compare_digest(digest, base64.b64decode(want))
    except (ValueError, TypeError):
        return False


def looks_like_hash(stored: str) -> bool:
    """True if `stored` is shaped like a hash made by hash_password (checked without the password)."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        return (
            scheme == "scrypt"
            and all(int(x) > 0 for x in (n, r, p))
            and len(base64.b64decode(salt, validate=True)) >= 8
            and len(base64.b64decode(digest, validate=True)) >= 16
        )
    except (ValueError, TypeError):
        return False


def new_secret() -> str:
    return secrets.token_urlsafe(48)


# ---- sessions and CSRF ---------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class Session:
    expires: int
    csrf: str


class Sessions:
    def __init__(
        self, secret: str, hours: int = 12, clock: Callable[[], float] = time.time
    ) -> None:
        if len(secret) < MIN_SECRET_CHARS:
            raise SecurityError(f"SESSION_SECRET must be at least {MIN_SECRET_CHARS} characters")
        self._key = secret.encode()
        self._ttl = hours * 3600
        self._clock = clock

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())

    def create(self) -> tuple[str, Session]:
        sess = Session(expires=int(self._clock()) + self._ttl, csrf=secrets.token_urlsafe(24))
        payload = _b64(json.dumps({"e": sess.expires, "c": sess.csrf}).encode())
        return f"{payload}.{self._sign(payload)}", sess

    def read(self, cookie: str | None) -> Session | None:
        if not cookie or cookie.count(".") != 1:
            return None
        payload, sig = cookie.split(".")
        if not _same(sig, self._sign(payload)):
            return None
        try:
            data = json.loads(_unb64(payload))
            sess = Session(expires=int(data["e"]), csrf=str(data["c"]))
        except (ValueError, KeyError, TypeError):
            return None
        return sess if sess.expires > self._clock() else None


def _same(a: str, b: str) -> bool:
    """Constant-time equality for strings a client controls. Bytes, because comparing str objects
    with non-ASCII characters raises, and a header must never turn into a server error."""
    return hmac.compare_digest(a.encode(), b.encode())


def csrf_ok(session: Session, sent: str | None) -> bool:
    return bool(sent) and _same(session.csrf, sent or "")


# ---- login rate limit ----------------------------------------------------------------------------


class LoginLimiter:
    """Counts failed logins per client key and overall. Blocked clients wait out the window."""

    def __init__(
        self,
        max_failures: int = 5,
        window_s: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max, self._window, self._clock = max_failures, window_s, clock
        self._by_key: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    def _trim(self, q: deque[float]) -> None:
        cutoff = self._clock() - self._window
        while q and q[0] < cutoff:
            q.popleft()

    def blocked(self, key: str) -> bool:
        q = self._by_key.setdefault(key, deque())
        self._trim(q)
        self._trim(self._all)
        return len(q) >= self._max or len(self._all) >= self._max * 4

    def fail(self, key: str) -> None:
        now = self._clock()
        self._by_key.setdefault(key, deque()).append(now)
        self._all.append(now)

    def success(self, key: str) -> None:
        self._by_key.pop(key, None)


# ---- hosts and binding ---------------------------------------------------------------------------


def host_allowed(host_header: str | None, allowed: Sequence[str]) -> bool:
    """`host_header` is the raw Host header (name or address, maybe with a port)."""
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8787
        name = host[1:].split("]")[0]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return name in {a.lower() for a in allowed}


def resolve_binds(configured: Sequence[str], tailscale_ip: Callable[[], str | None]) -> list[str]:
    """Turn the configured bind list into addresses, refusing anything that is not loopback or the
    Tailscale interface. The word `tailscale` means this Mac's Tailscale address (skipped, with the
    server still bound to loopback, if Tailscale is not running)."""
    out: list[str] = []
    for item in configured:
        if item.strip().lower() == "tailscale":
            ip = tailscale_ip()
            if ip is not None:
                out.append(check_bind(ip))
            continue
        out.append(check_bind(item))
    if not out:
        out.append("127.0.0.1")
    return list(dict.fromkeys(out))


def check_bind(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError as exc:
        raise SecurityError(f"{address!r} is not an IP address") from exc
    if ip.is_unspecified:
        raise SecurityError("refusing to bind to every interface (0.0.0.0 or ::)")
    if ip.is_loopback or (ip.version == 4 and ip in TAILSCALE_NET):
        return str(ip)
    raise SecurityError(
        f"refusing to bind to {ip}: only loopback and the Tailscale range 100.64.0.0/10 are allowed"
    )
