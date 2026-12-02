"""Admin TOTP MFA. Real crypto/TOTP/DB; no external service."""
import json
import sqlite3
import time

import pytest
from conftest import Client, make_admin
from cryptography.fernet import Fernet
from test_costs_retries import make, ok_openai, rows

from app import mfa


def test_totp_matches_rfc6238_vector_and_rejects_replay_and_malformed():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # ASCII "12345678901234567890"
    assert mfa.hotp(secret, 59 // 30) == "287082"        # RFC 6238 appendix B, T=59 (8-digit 94287082, last 6)
    assert mfa.hotp(secret, 1111111109 // 30) == "081804"
    assert mfa.verify_totp(secret, "287082", now=59) == 1
    assert mfa.verify_totp(secret, "287082", last_counter=1, now=59) is None, "replay"
    assert mfa.verify_totp(secret, "287082", now=59 + 300) is None, "outside the +-1 step window"
    for bad in ("", "12345", "abcdef", "1234567", None):
        assert mfa.verify_totp(secret, bad, now=59) is None


@pytest.fixture()
def app(env, monkeypatch):
    monkeypatch.setenv("MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return make(env, monkeypatch, lambda r: ok_openai())


def code_now(secret):
    return mfa.hotp(secret, int(time.time() // 30))


def enrol(app, c):
    sec = c.post("/api/admin/mfa/setup").json()["secret"]
    r = c.post("/api/admin/mfa/enable", {"code": code_now(sec)})
    assert r.status_code == 200, r.text
    return sec, r.json()["recovery_codes"]


def mk_admin(app, email="admin@example.com"):
    c = Client(app).__enter__()
    c.signup(email); make_admin(app, email)
    return c


def test_unenrolled_admin_and_normal_users_log_in_exactly_as_before(app):
    with mk_admin(app) as a:
        pass
    with Client(app) as c2:
        assert c2.login("admin@example.com").status_code == 200
    with Client(app) as u:
        u.signup("u@example.com")
    with Client(app) as u2:
        assert u2.login("u@example.com").status_code == 200


def test_enrol_then_login_requires_second_factor(app):
    a = mk_admin(app)
    sec, codes = enrol(app, a)
    assert len(codes) == 8
    with Client(app) as c:
        r = c.login("admin@example.com")
        assert r.status_code == 401 and r.json()["error"]["code"] == "mfa_required"
        assert "sid" not in c.c.cookies, "no session before the second factor"
        r = c.c.post("/api/auth/login", json={"email": "admin@example.com", "password": "correct-horse-battery", "mfa_code": "000000"})
        assert r.status_code == 401 and r.json()["error"]["code"] == "bad_mfa"
        r = c.c.post("/api/auth/login", json={"email": "admin@example.com", "password": "correct-horse-battery", "mfa_code": mfa.hotp(sec, int(time.time() // 30) + 1)})
        assert r.status_code == 200  # enrolment already spent the current step; the next one is inside the window
    a.__exit__()


def test_totp_code_cannot_be_replayed_and_wrong_password_never_reveals_mfa(app):
    a = mk_admin(app); sec, _ = enrol(app, a)
    body = {"email": "admin@example.com", "password": "correct-horse-battery"}
    with Client(app) as c:
        # enrolment consumed this counter, so the same code is already spent
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": code_now(sec)}).status_code == 401
        nxt = mfa.hotp(sec, int(time.time() // 30) + 1)  # next step is inside the window
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": nxt}).status_code == 200
    with Client(app) as c:
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": nxt}).status_code == 401, "replay of a used code"
        r = c.c.post("/api/auth/login", json={"email": "admin@example.com", "password": "wrong", "mfa_code": "123456"})
        assert r.status_code == 401 and r.json()["error"]["code"] == "bad_credentials"
    a.__exit__()


def test_recovery_codes_are_single_use_and_stored_hashed(app):
    a = mk_admin(app); sec, codes = enrol(app, a)
    body = {"email": "admin@example.com", "password": "correct-horse-battery"}
    with Client(app) as c:
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": codes[0]}).status_code == 200
    with Client(app) as c:
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": codes[0]}).status_code == 401
        assert c.c.post("/api/auth/login", json={**body, "mfa_code": codes[1]}).status_code == 200
    stored = rows(app, "SELECT recovery_hashes, secret_enc FROM admin_mfa")[0]
    assert all(x not in stored["recovery_hashes"] for x in codes), "recovery codes are not stored in clear"
    assert sec not in stored["secret_enc"], "TOTP secret is encrypted at rest"
    assert len(json.loads(stored["recovery_hashes"])) == 6
    assert any(r["action"] == "mfa_recovery_code_used" for r in rows(app, "SELECT action FROM audit_log"))
    a.__exit__()


def test_bad_codes_are_rate_limited(app):
    a = mk_admin(app); enrol(app, a)
    body = {"email": "admin@example.com", "password": "correct-horse-battery", "mfa_code": "000000"}
    with Client(app) as c:
        codes = [c.c.post("/api/auth/login", json=body).status_code for _ in range(9)]
    assert 429 in codes
    a.__exit__()


def test_enabling_signs_out_other_devices_but_not_this_one(app):
    a = mk_admin(app)
    with Client(app) as other:
        assert other.login("admin@example.com").status_code == 200
        assert other.get("/api/me").status_code == 200
        enrol(app, a)
        assert other.get("/api/me").status_code == 401
    assert a.get("/api/me").status_code == 200
    a.__exit__()


def test_disable_needs_password_and_code(app):
    a = mk_admin(app); sec, codes = enrol(app, a)
    assert a.post("/api/admin/mfa/disable", {"password": "nope", "code": codes[0]}).status_code == 403
    assert a.post("/api/admin/mfa/disable", {"password": "correct-horse-battery", "code": "000000"}).status_code == 401
    assert a.post("/api/admin/mfa/disable", {"password": "correct-horse-battery", "code": codes[0]}).status_code == 200
    assert rows(app, "SELECT 1 FROM admin_mfa") == []
    with Client(app) as c:
        assert c.login("admin@example.com").status_code == 200
    a.__exit__()


def test_non_admin_cannot_touch_mfa_endpoints(app):
    with Client(app) as u:
        u.signup("u@example.com")
        assert u.get("/api/admin/mfa").status_code == 403
        assert u.post("/api/admin/mfa/setup").status_code == 403


def test_setup_refused_without_server_key_instead_of_using_a_default(env, monkeypatch):
    monkeypatch.delenv("MFA_ENCRYPTION_KEY", raising=False)
    app = make(env, monkeypatch, lambda r: ok_openai())
    a = mk_admin(app)
    r = a.post("/api/admin/mfa/setup")
    assert r.status_code == 409 and r.json()["error"]["code"] == "mfa_unavailable"
    assert a.get("/api/admin/mfa").json()["available"] is False
    a.__exit__()


def test_require_mfa_flag_blocks_unenrolled_admin_tools_but_not_enrolment(env, monkeypatch):
    monkeypatch.setenv("MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("ADMIN_REQUIRE_MFA", "true")
    app = make(env, monkeypatch, lambda r: ok_openai())
    a = mk_admin(app)
    assert a.get("/api/admin/stats").status_code == 403
    assert a.get("/api/admin/stats").json()["error"]["code"] == "mfa_enrollment_required"
    assert a.get("/api/admin/mfa").status_code == 200  # can still reach enrolment: no lock-out
    enrol(app, a)
    assert a.get("/api/admin/stats").status_code == 200
    a.__exit__()


def test_cli_reset_is_the_lost_device_recovery(app, env):
    from app import cli
    a = mk_admin(app); enrol(app, a)
    assert cli.main(["x", "mfa-reset", "admin@example.com"]) == 0
    assert rows(app, "SELECT 1 FROM admin_mfa") == []
    with Client(app) as c:
        assert c.login("admin@example.com").status_code == 200
    assert cli.main(["x", "mfa-reset", "admin@example.com"]) == 1
    a.__exit__()


def test_migration_8_additive(env):
    from app import db
    p = str(env / "m8.db"); db.migrate(p); db.migrate(p)
    assert sqlite3.connect(p).execute("PRAGMA user_version").fetchone()[0] >= 8
