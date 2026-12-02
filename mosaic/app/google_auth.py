"""Google sign-in helpers (OAuth 2.0 authorization-code flow with PKCE).
Pure logic only: no network and no web-framework objects. app/main.py owns the HTTP side (redirects, the HTTP client, cookies, sessions).
Every database statement here uses the same SQL subset as the rest of the app, so it runs unchanged on SQLite and on MongoDB."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from . import db, security

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
COOKIE = "gstate"
COOKIE_PATH = "/api/auth/google"
TTL_S = 600
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")
_PREFIX = b"mosaic-google-state-v1:"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def new_pkce() -> tuple[str, str, str]:
    """(state, code_verifier, S256 code_challenge). Verifier is 86 URL-safe characters (RFC 7636 allows 43 to 128)."""
    verifier = secrets.token_urlsafe(64)
    return security.new_token(), verifier, _b64(hashlib.sha256(verifier.encode()).digest())


def seal_state(secret: str, state: str, verifier: str, now: float | None = None) -> str:
    """Cookie value: base64url(JSON{state, verifier, expiry}) + '.' + HMAC-SHA256. Tamper-proof and short-lived; the verifier never leaves the user's browser except to us."""
    payload = _b64(json.dumps({"s": state, "v": verifier, "e": int((now if now is not None else time.time()) + TTL_S)}, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), _PREFIX + payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def open_state(secret: str, cookie: str, now: float | None = None) -> tuple[str, str] | None:
    """(state, verifier) when the cookie is authentic and unexpired, otherwise None."""
    try:
        payload, sig = cookie.split(".", 1)
        if not security.verify_hmac(secret, _PREFIX + payload.encode(), sig):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if int(data["e"]) < (now if now is not None else time.time()):
            return None
        s, v = data["s"], data["v"]
        return (s, v) if isinstance(s, str) and isinstance(v, str) and s and v else None
    except Exception:
        return None


def state_matches(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    return AUTH_URL + "?" + urlencode({"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": "openid email profile",
                                       "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account"})


def parse_userinfo(info: Any) -> tuple[dict | None, str | None]:
    """(profile, None) or (None, error_code). Requires a stable `sub`, a well-formed e-mail and email_verified == true."""
    if not isinstance(info, dict):
        return None, "google_failed"
    sub, email = info.get("sub"), info.get("email")
    if not isinstance(sub, str) or not sub or len(sub) > 255 or not isinstance(email, str):
        return None, "google_failed"
    email = email.strip().lower()
    if len(email) > 320 or not _EMAIL_RE.match(email):
        return None, "google_failed"
    verified = info.get("email_verified")
    if not (verified is True or verified == "true"):
        return None, "google_unverified"
    name = info.get("name")
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()[:200] if isinstance(name, str) else ""
    return {"sub": sub, "email": email, "name": name or None}, None


def _unusable_hash() -> str:
    return "!" + secrets.token_urlsafe(32)  # not a valid scrypt string: security.verify_password() rejects it for every input


def _gate(u) -> tuple[str | None, str | None]:
    if u["disabled"]:
        return None, "disabled"
    if u["role"] == "admin":
        return None, "admin_use_password"  # Google sign-in would bypass the admin second factor
    return u["id"], None


def _audit(c, action: str, uid: str) -> None:
    c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)", (None, action, uid, "", db.now()))


def resolve_user(c, grant: int, p: dict, canon: str) -> tuple[str | None, str | None]:
    """Runs inside ONE transaction. Returns (user_id, None) or (None, error_code); nothing is written when an error is returned.
    a) known Google account -> that user. b) same canonical e-mail -> link (neutralising a pre-registered, never-verified account). c) otherwise create."""
    now = db.now()
    sub, email, name = p["sub"], p["email"], p["name"]
    prof = c.execute("SELECT user_id FROM user_profiles WHERE google_sub=?", (sub,)).fetchone()
    if prof:
        u = c.execute("SELECT id,disabled,role FROM users WHERE id=?", (prof["user_id"],)).fetchone()
        if u:
            return _gate(u)
        c.execute("DELETE FROM user_profiles WHERE user_id=?", (prof["user_id"],))  # orphan (MongoDB has no foreign keys): drop it so the sub can be linked again
    u = c.execute("SELECT id,disabled,role,email_verified,password_hash FROM users WHERE email_canonical=?", (canon,)).fetchone() \
        or c.execute("SELECT id,disabled,role,email_verified,password_hash FROM users WHERE email=?", (email,)).fetchone()
    if u:
        uid, bad = _gate(u)
        if bad:
            return None, bad
        existing = c.execute("SELECT google_sub, full_name FROM user_profiles WHERE user_id=?", (u["id"],)).fetchone()
        if existing and existing["google_sub"] and existing["google_sub"] != sub:
            return None, "google_failed"  # this account is already linked to a DIFFERENT Google account: never relink silently
        had_password = bool(u["email_verified"]) and not str(u["password_hash"]).startswith("!")
        if not u["email_verified"]:
            # Someone may have registered this address with a password they chose, without ever proving they own the mailbox. Google just proved the
            # real owner does: lock the squatter out (new unusable password, every session revoked) before the owner is signed in.
            c.execute("UPDATE users SET password_hash=?, email_verified=1 WHERE id=?", (_unusable_hash(), uid))
            c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            g = c.execute("INSERT OR IGNORE INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
                          (uid, f"signup:{uid}", "grant", grant, "complete", "free plan (email verified)", now))  # same idempotent grant the e-mail link would have made
            if g.rowcount:
                c.execute("UPDATE users SET credits=credits+? WHERE id=?", (grant, uid))
            _audit(c, "google_link_unverified_reset", uid)
        else:
            _audit(c, "google_link", uid)
        provider = "password" if had_password else "google"
        if existing:
            c.execute("UPDATE user_profiles SET google_sub=?, full_name=?, auth_provider=?, updated_at=? WHERE user_id=?",
                      (sub, existing["full_name"] or name, provider, now, uid))
        else:
            c.execute("INSERT INTO user_profiles(user_id,full_name,google_sub,auth_provider,created_at,updated_at) VALUES (?,?,?,?,?,?)", (uid, name, sub, provider, now, now))
        return uid, None
    uid = db.new_id()
    c.execute("INSERT INTO users(id,email,email_canonical,password_hash,plan,credits,email_verified,credits_period_start,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
              (uid, email, canon, _unusable_hash(), "free", grant, 1, now, now))
    c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
              (uid, f"signup:{uid}", "grant", grant, "complete", "free plan (email verified)", now))
    c.execute("INSERT INTO user_profiles(user_id,full_name,google_sub,auth_provider,created_at,updated_at) VALUES (?,?,?,?,?,?)", (uid, name, sub, "google", now, now))
    return uid, None
