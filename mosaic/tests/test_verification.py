"""Email verification, recovery and abuse controls. Mail is captured from the log hook (no SMTP involved)."""
import re

import httpx2 as httpx
import pytest
from conftest import Client, handler

from app.config import Settings
from app.main import create_app


@pytest.fixture
def vapp(env, monkeypatch):
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "true")
    return create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.fixture
def outbox(monkeypatch):
    box = []
    import app.main as m
    monkeypatch.setattr(m, "send_mail", lambda s, to, subject, text, log: box.append((to, subject, text)) or True)
    return box


def token_from(box, idx=-1):
    return re.search(r"token=([\w-]+)", box[idx][2]).group(1)


def test_signup_is_neutral_grants_nothing_until_verified(vapp, outbox):
    with Client(vapp) as c:
        r = c.signup()
        assert r.status_code == 202 and "csrf" not in r.json() and "sid" not in r.cookies
        assert c.get("/api/me").status_code == 401                      # no session from sign-up
        assert c.login("a@example.com").status_code == 403             # correct password, unverified
        assert c.login("a@example.com", "wrong-wrong-wrong").status_code == 401   # no state leak on wrong password
        tok = token_from(outbox)
        assert c.c.post("/api/auth/verify", json={"token": "nope"}).status_code == 400
        assert c.c.post("/api/auth/verify", json={"token": tok}).status_code == 200
        assert c.c.post("/api/auth/verify", json={"token": tok}).status_code == 400   # single use
        assert c.login("a@example.com").status_code == 200
        assert c.get("/api/me").json()["user"]["credits"] == 30         # granted exactly once
        c.c.post("/api/auth/verify", json={"token": tok})
        assert c.get("/api/me").json()["user"]["credits"] == 30


def test_duplicate_signup_looks_identical_and_plus_alias_blocked(vapp, outbox):
    with Client(vapp) as c1, Client(vapp) as c2:
        a = c1.signup("dot.ted@gmail.com")
        b = c2.signup("dot.ted@gmail.com")
        assert a.status_code == b.status_code == 202 and a.json() == b.json()
        assert c2.signup("dotted+spam@gmail.com").status_code == 202    # accepted shape, but no second account
        import os

        from app import db as _db
        n = _db.connect(os.environ["DATABASE_PATH"]).execute("SELECT COUNT(*) FROM users").fetchone()[0]
        assert n == 1


def test_disposable_domain_and_resend_rotation(vapp, outbox):
    with Client(vapp) as c:
        assert c.signup("x@mailinator.com").status_code == 422
        c.signup()
        first = token_from(outbox)
        assert c.c.post("/api/auth/resend", json={"email": "a@example.com"}).status_code == 200
        second = token_from(outbox)
        assert first != second
        assert c.c.post("/api/auth/verify", json={"token": first}).status_code == 400   # older link dead
        assert c.c.post("/api/auth/verify", json={"token": second}).status_code == 200
        r = c.c.post("/api/auth/resend", json={"email": "ghost@example.com"})
        assert r.status_code == 200                                      # no enumeration
        assert len(outbox) == 2


def test_reset_rotates_tokens_and_revokes_sessions(app, outbox):
    with Client(app) as c:
        c.signup()
        c.c.post("/api/auth/forgot", json={"email": "a@example.com"})
        t1 = token_from(outbox)
        c.c.post("/api/auth/forgot", json={"email": "a@example.com"})
        t2 = token_from(outbox)
        assert c.c.post("/api/auth/reset", json={"token": t1, "password": "brand-new-password"}).status_code == 400
        assert c.c.post("/api/auth/reset", json={"token": t2, "password": "brand-new-password"}).status_code == 200
        assert c.get("/api/me").status_code == 401                       # old session revoked
        assert c.login("a@example.com", "brand-new-password").status_code == 200


def test_migration_is_additive_and_idempotent(env):
    import os
    import sqlite3

    from app import db
    path = os.environ["DATABASE_PATH"]
    db.migrate(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO users(id,email,password_hash,credits_period_start,created_at,credits) VALUES ('u1','Old@Example.com','x',1,1,7)")
    con.execute("PRAGMA user_version=0"); con.commit(); con.close()   # simulate a Phase 1 database
    db.migrate(path); db.migrate(path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert con.execute("SELECT credits,email_canonical FROM users WHERE id='u1'").fetchone() == (7, "old@example.com")
