"""Continue with Google. Google's endpoints are MOCKED at the HTTP transport (httpx2.MockTransport): nothing here proves the real Google flow works."""
import re
from urllib.parse import parse_qs, urlparse

import httpx2 as httpx
import pytest
from conftest import Client

from app import db, google_auth
from app.config import Settings
from app.main import create_app

INFO = {"sub": "g-1", "email": "Ann@Example.com", "email_verified": True, "name": "Ann Lee"}
SEEN = {}


def google_handler(request):
    h = request.url.host
    if h == "oauth2.googleapis.com":
        SEEN["token_form"] = parse_qs(request.content.decode())
        if SEEN.get("token_fail"):
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": "at-123", "token_type": "Bearer"})
    if h == "openidconnect.googleapis.com":
        SEEN["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=SEEN["info"])
    raise AssertionError(f"unexpected host {h}")


@pytest.fixture
def gapp(env, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsecret-not-real")
    SEEN.clear(); SEEN["info"] = dict(INFO)
    return create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(google_handler)))


def begin(c):
    """Runs /start, returns the state Google would echo back."""
    r = c.get("/api/auth/google/start", follow_redirects=False)
    assert r.status_code == 302
    return r, parse_qs(urlparse(r.headers["location"]).query)["state"][0]


def callback(c, state, **q):
    q = {"code": "auth-code", "state": state, **q}
    return c.get("/api/auth/google/callback", params=q, follow_redirects=False)


def sign_in(c, info=None):
    if info is not None:
        SEEN["info"] = info
    _, st = begin(c.c)
    return callback(c.c, st)


def rows(app, sql, args=()):
    with db.read(app.state.settings.db_path) as cx:
        return [dict(r) for r in cx.execute(sql, args).fetchall()]


def test_start_redirect_has_pkce_and_secure_cookie(gapp):
    with Client(gapp) as c:
        r, state = begin(c.c)
        u = urlparse(r.headers["location"]); q = parse_qs(u.query)
        assert f"{u.scheme}://{u.netloc}{u.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
        assert q["client_id"] == ["cid.apps.googleusercontent.com"] and q["response_type"] == ["code"]
        assert q["scope"] == ["openid email profile"] and q["prompt"] == ["select_account"]
        assert q["code_challenge_method"] == ["S256"] and len(q["code_challenge"][0]) == 43
        assert q["redirect_uri"] == ["http://localhost:8000/api/auth/google/callback"] or q["redirect_uri"][0].endswith("/api/auth/google/callback")
        ck = r.headers["set-cookie"].lower()
        assert "httponly" in ck and "samesite=lax" in ck and "max-age=600" in ck and "gsecret" not in ck
        assert state


def test_new_user_gets_free_credits_and_profile(gapp):
    with Client(gapp) as c:
        r = sign_in(c)
        assert r.status_code == 302 and r.headers["location"] == "/app"
        sid = [h for h in r.headers.get_list("set-cookie") if h.startswith("sid=")]
        assert sid and "httponly" in sid[0].lower() and "samesite=lax" in sid[0].lower()
        assert c.get("/api/me").status_code == 200
        f = SEEN["token_form"]
        assert f["code_verifier"][0] and f["client_secret"] == ["gsecret-not-real"] and f["code"] == ["auth-code"]
        assert SEEN["auth"] == "Bearer at-123"
    u = rows(gapp, "SELECT * FROM users WHERE email=?", ("ann@example.com",))[0]
    free = gapp.state.settings.catalog()["plans"]["free"]["monthly_credits"]
    assert u["email_verified"] == 1 and u["plan"] == "free" and u["credits"] == free and u["password_hash"].startswith("!")
    led = rows(gapp, "SELECT * FROM ledger WHERE user_id=?", (u["id"],))
    assert [(x["request_id"], x["kind"], x["amount"], x["note"]) for x in led] == [(f"signup:{u['id']}", "grant", free, "free plan (email verified)")]
    p = rows(gapp, "SELECT * FROM user_profiles WHERE user_id=?", (u["id"],))[0]
    assert (p["full_name"], p["google_sub"], p["auth_provider"]) == ("Ann Lee", "g-1", "google")


def test_returning_user_matched_by_google_sub_even_if_email_changed(gapp):
    with Client(gapp) as c:
        sign_in(c)
    with Client(gapp) as c2:
        r = sign_in(c2, {**INFO, "email": "new.address@example.com"})
        assert r.headers["location"] == "/app" and c2.get("/api/me").status_code == 200
    assert len(rows(gapp, "SELECT id FROM users")) == 1 and len(rows(gapp, "SELECT * FROM user_profiles")) == 1
    assert len(rows(gapp, "SELECT * FROM ledger WHERE kind='grant'")) == 1  # no second grant


def test_links_to_existing_verified_password_account(gapp):
    with Client(gapp) as c:
        assert c.signup("ann@example.com").status_code == 201
    pw = rows(gapp, "SELECT id,password_hash,credits FROM users")[0]
    with Client(gapp) as c2:
        r = sign_in(c2, {**INFO, "email": "ann@example.com"})
        assert r.headers["location"] == "/app"
        assert c2.get("/api/me").status_code == 200
    u = rows(gapp, "SELECT * FROM users")
    assert len(u) == 1 and u[0]["id"] == pw["id"]
    assert u[0]["password_hash"] == pw["password_hash"] and u[0]["credits"] == pw["credits"]  # password still works, nothing re-granted
    p = rows(gapp, "SELECT * FROM user_profiles")[0]
    assert (p["user_id"], p["google_sub"], p["auth_provider"], p["full_name"]) == (pw["id"], "g-1", "password", "Ann Lee")
    with Client(gapp) as c3:
        assert c3.login("ann@example.com").status_code == 200


def test_links_to_unverified_squatter_and_locks_out_password(gapp, monkeypatch):
    monkeypatch.setenv("REQUIRE_EMAIL_VERIFICATION", "true")
    app2 = create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(google_handler)))
    SEEN["info"] = dict(INFO)
    with Client(app2) as squatter:
        assert squatter.signup("ann@example.com", "attacker-chosen-pw").status_code == 202  # verification required: neutral reply, no session
        sq = rows(app2, "SELECT * FROM users")[0]
        assert sq["email_verified"] == 0 and sq["credits"] == 0
        with Client(app2) as owner:
            assert sign_in(owner).headers["location"] == "/app"
            assert owner.get("/api/me").status_code == 200
        u = rows(app2, "SELECT * FROM users")
        assert len(u) == 1 and u[0]["id"] == sq["id"] and u[0]["email_verified"] == 1 and u[0]["password_hash"].startswith("!")
        assert u[0]["credits"] == app2.state.settings.catalog()["plans"]["free"]["monthly_credits"]
        assert len(rows(app2, "SELECT * FROM ledger WHERE kind='grant'")) == 1
        with Client(app2) as other:
            assert other.login("ann@example.com", "attacker-chosen-pw").status_code in (401, 403)
    assert rows(app2, "SELECT auth_provider FROM user_profiles")[0]["auth_provider"] == "google"


def test_state_mismatch_and_missing_cookie_rejected(gapp):
    with Client(gapp) as c:
        begin(c.c)
        r = callback(c.c, "forged-state")
        assert r.headers["location"] == "/login?error=google_failed" and c.get("/api/me").status_code == 401
    with Client(gapp) as fresh:  # callback without ever visiting /start: no cookie
        r = callback(fresh.c, "anything")
        assert r.headers["location"] == "/login?error=google_failed"
    assert rows(gapp, "SELECT id FROM users") == [] and "token_form" not in SEEN  # Google was never even called


def test_tampered_or_expired_state_cookie_rejected(gapp):
    s = gapp.state.settings
    good = google_auth.seal_state(s.google_client_secret, "st", "ver", now=1000)
    assert google_auth.open_state(s.google_client_secret, good, now=1100) == ("st", "ver")
    assert google_auth.open_state(s.google_client_secret, good, now=1000 + google_auth.TTL_S + 1) is None
    assert google_auth.open_state(s.google_client_secret, good[:-1] + ("0" if good[-1] != "0" else "1"), now=1100) is None
    assert google_auth.open_state("other-secret", good, now=1100) is None


def test_cancelled_and_missing_code(gapp):
    with Client(gapp) as c:
        _, st = begin(c.c)
        assert c.get("/api/auth/google/callback", params={"error": "access_denied", "state": st}, follow_redirects=False).headers["location"] == "/login?error=google_cancelled"
        assert c.get("/api/auth/google/callback", params={"state": st}, follow_redirects=False).headers["location"] == "/login?error=google_cancelled"


def test_state_cookie_is_single_use(gapp):
    with Client(gapp) as c:
        _, st = begin(c.c)
        assert callback(c.c, st).headers["location"] == "/app"
        c.c.cookies.delete("sid")
        # replaying the same callback: the gstate cookie was cleared, so it must fail
        assert callback(c.c, st).headers["location"] == "/login?error=google_failed"


def test_email_not_verified_by_google(gapp):
    with Client(gapp) as c:
        for v in (False, "false", None):
            r = sign_in(c, {**INFO, "email_verified": v})
            assert r.headers["location"] == "/login?error=google_unverified"
        assert c.get("/api/me").status_code == 401
    assert rows(gapp, "SELECT id FROM users") == [] and rows(gapp, "SELECT * FROM user_profiles") == []


def test_token_exchange_failure(gapp):
    SEEN["token_fail"] = True
    with Client(gapp) as c:
        assert sign_in(c).headers["location"] == "/login?error=google_failed"
    assert rows(gapp, "SELECT id FROM users") == []


def test_disabled_user_refused(gapp):
    with Client(gapp) as c:
        sign_in(c)
    uid = rows(gapp, "SELECT id FROM users")[0]["id"]
    db.run_tx(gapp.state.settings.db_path, lambda cx: cx.execute("UPDATE users SET disabled=1 WHERE id=?", (uid,)))
    with Client(gapp) as c2:
        assert sign_in(c2).headers["location"] == "/login?error=disabled" and c2.get("/api/me").status_code == 401
    db.run_tx(gapp.state.settings.db_path, lambda cx: cx.execute("UPDATE users SET disabled=1 WHERE id=?", (uid,)))
    with Client(gapp) as c3:  # a disabled account found by e-mail (not sub) is refused as well
        db.run_tx(gapp.state.settings.db_path, lambda cx: cx.execute("DELETE FROM user_profiles WHERE user_id=?", (uid,)))
        assert sign_in(c3).headers["location"] == "/login?error=disabled"


def test_admin_cannot_use_google(gapp):
    with Client(gapp) as c:
        c.signup("ann@example.com")
    uid = rows(gapp, "SELECT id FROM users")[0]["id"]
    db.run_tx(gapp.state.settings.db_path, lambda cx: cx.execute("UPDATE users SET role='admin' WHERE id=?", (uid,)))
    with Client(gapp) as c2:
        assert sign_in(c2).headers["location"] == "/login?error=admin_use_password" and c2.get("/api/me").status_code == 401
    assert rows(gapp, "SELECT * FROM user_profiles") == []  # nothing linked


def test_account_already_linked_to_other_google_account_refused(gapp):
    with Client(gapp) as c:
        sign_in(c)
    with Client(gapp) as c2:
        r = sign_in(c2, {**INFO, "sub": "g-2"})
        assert r.headers["location"] == "/login?error=google_failed" and c2.get("/api/me").status_code == 401
    assert rows(gapp, "SELECT google_sub FROM user_profiles")[0]["google_sub"] == "g-1"


def test_providers_endpoint_and_rate_limit(gapp):
    with Client(gapp) as c:
        assert c.get("/api/auth/providers").json() == {"google": True}
        last = None
        for _ in range(35):
            last = c.get("/api/auth/google/start", follow_redirects=False)
        assert last.headers["location"] == "/login?error=google_failed"


def test_feature_off_without_credentials(env, monkeypatch):
    for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    off = create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(google_handler)))
    with Client(off) as c:
        assert c.get("/api/auth/providers").json() == {"google": False}
        assert c.get("/api/auth/google/start", follow_redirects=False).status_code == 404
        assert c.get("/api/auth/google/callback", params={"code": "x", "state": "y"}, follow_redirects=False).status_code == 404
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "only-id")  # id without secret is still OFF
    half = create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(google_handler)))
    with Client(half) as c:
        assert c.get("/api/auth/providers").json() == {"google": False}


def test_password_flow_unchanged_and_profile_deleted_with_account(gapp):
    from app import integrity
    path = gapp.state.settings.db_path
    with Client(gapp) as c:
        assert c.signup("pw@example.com").status_code == 201
        assert c.login("pw@example.com").status_code == 200
    with Client(gapp) as g:
        sign_in(g, {**INFO, "sub": "g-9", "email": "pw@example.com"})  # links to the password account
        uid = rows(gapp, "SELECT id FROM users WHERE email='pw@example.com'")[0]["id"]
        assert rows(gapp, "SELECT * FROM user_profiles WHERE user_id=?", (uid,))
        g.csrf = g.c.get("/api/me").json().get("csrf", "") or g.csrf
        r = g.delete("/api/account", {"password": "correct-horse-battery"})
        assert r.status_code == 200, r.text
    assert rows(gapp, "SELECT * FROM users WHERE id=?", (uid,)) == []
    assert rows(gapp, "SELECT * FROM user_profiles WHERE user_id=?", (uid,)) == []
    # MongoDB has no foreign keys: a profile row that survives (concurrent insert) is removed by the second-pass purge, and the sweep derives user_profiles from the schema
    from app import mongo_schema
    assert {"col": "user_id", "parent": "users", "pcol": "id", "on_delete": "CASCADE"} in mongo_schema.TABLES["user_profiles"]["fks"]
    assert mongo_schema.SCHEMA_VERSION == db.MIGRATIONS[-1][0] == 11
    assert integrity.purge_children(path, "users", uid) == 0


def test_static_ui_has_no_inline_script_and_button_is_a_link():
    html = open("static/auth.html").read()
    assert re.search(r'<a class="btn gbtn" id="gbtn" href="/api/auth/google/start"', html) and "<script>" not in html and "onclick" not in html
    assert 'id="gwrap" class="hide"' in html  # hidden until /api/auth/providers says google=true
