"""Password hashing, session tokens, CSRF, rate limiting, security headers."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from starlette.middleware.base import BaseHTTPMiddleware

from . import db

# scrypt parameters (OWASP-acceptable interactive profile). Stdlib only: no unvetted dependency.
_N, _R, _P = 2**15, 8, 1


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=128 * 1024 * 1024, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt_b64, dk_b64 = stored.split("$")
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p),
                            maxmem=128 * 1024 * 1024, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


# A real hash to burn time on when the email doesn't exist (blunts user enumeration by timing).
DUMMY_HASH = hash_password("dummy-password-for-timing")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def rate_limit(path: str, key: str, limit: int, window_s: int) -> bool:
    """Sliding-window limiter stored in the DB so it works across worker processes. Returns True if the request is allowed.
    Admit-then-check: our hit is written first (autocommit, immediately visible to every other worker) and counted afterwards; if the
    window is over the limit we withdraw our own hit. Concurrent callers can both be refused, but never both be over-admitted, which a
    count-then-insert inside separate MongoDB snapshot transactions would allow."""
    t = db.now()
    c = db.connect(path)
    try:
        c.execute("DELETE FROM rate_hits WHERE ts < ?", (t - 86400,))
        hit = c.execute("INSERT INTO rate_hits(key, ts) VALUES (?,?)", (key, t)).lastrowid
        n = c.execute("SELECT COUNT(*) FROM rate_hits WHERE key=? AND ts>?", (key, t - window_s)).fetchone()[0]
        if n > limit:
            c.execute("DELETE FROM rate_hits WHERE rowid=?", (hit,))
            return False
        return True
    finally:
        c.close()


def verify_hmac(secret: str, payload: bytes, signature: str) -> bool:
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


class SecurityHeaders(BaseHTTPMiddleware):
    def __init__(self, app, hsts: bool):
        super().__init__(app)
        self.hsts = hsts

    async def dispatch(self, request, call_next):
        rid = request.headers.get("x-request-id") or secrets.token_hex(8)
        request.state.request_id = rid
        resp = await call_next(request)
        resp.headers["X-Request-ID"] = rid
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        resp.headers["Content-Security-Policy"] = CSP
        if self.hsts:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp


def canonical_email(email: str) -> str:
    """One mailbox, one account: lowercases, strips +tags, and removes dots for Gmail-family domains.
    Used only to block duplicate sign-ups; the address the user typed is what we send mail to."""
    local, _, domain = email.strip().lower().partition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


# Small built-in seed list; extend with BLOCKED_EMAIL_DOMAINS (comma separated). This is friction, not a guarantee.
DISPOSABLE_DOMAINS = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
                      "trashmail.com", "sharklasers.com", "getnada.com", "throwawaymail.com", "maildrop.cc"}
