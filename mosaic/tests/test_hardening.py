"""Malformed-input hardening. Found by fuzzing during the 2026-12-02 audit: ?days=abc and a 20-digit ?before= on admin/usage
routes raised unhandled exceptions (HTTP 500). Providers MOCKED."""
import collections
import json
import re
from pathlib import Path

import pytest
from conftest import Client, make_admin
from test_costs_retries import chat, make, ok_openai

from app.main import qint

BAD = ["abc", "-5", "99999999999999999999", "", "1e9", "%00", "' OR 1=1--", "0", "NaN", "9" * 400, " 12 ", "1.5", "٣"]
GET_PARAMS = {
    "/api/admin/finance": ["days"], "/api/admin/stats": ["days"], "/api/admin/users": ["limit", "offset", "q", "before"],
    "/api/conversations": ["limit", "before", "q", "archived", "project_id"], "/api/conversations/x/messages": ["limit", "before"],
    "/api/files": ["limit"], "/api/usage": ["limit", "days", "before"],
}


def test_qint_never_raises_and_always_bindable():
    for v in BAD + [None]:
        r = qint(v, None)
        assert r is None or 0 <= r <= 2**62
    assert qint("12", None) == 12 and qint("abc", 30) == 30 and qint("-5", 30, 1, 365) == 1 and qint("9" * 50, 30, 1, 365) == 365


def test_no_get_route_returns_500_on_malformed_query(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai())
    bad = []
    with Client(app) as c:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        assert chat(c).status_code == 200
        for path, params in GET_PARAMS.items():
            for p in params:
                for v in BAD:
                    r = c.get(path, params={p: v})
                    if r.status_code >= 500:
                        bad.append((path, p, v[:12], r.status_code))
    assert not bad, bad


def test_finance_days_is_clamped_not_rejected(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        assert c.get("/api/admin/finance?days=abc").json()["window_days"] == 30
        assert c.get("/api/admin/finance?days=0").json()["window_days"] == 1
        assert c.get("/api/admin/finance?days=99999").json()["window_days"] == 365


@pytest.mark.parametrize("cl", ["abc", "-1", "99999999999999999999", ""])
def test_malformed_content_length_is_not_a_500(env, monkeypatch, cl):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup()
        r = c.c.post("/api/chat", content=b'{"model":"openai:gpt-main","content":"x"}',
                     headers={"X-CSRF-Token": c.csrf, "content-type": "application/json", "content-length": cl})
        assert r.status_code < 500, (cl, r.status_code, r.text[:200])


BODIES = [{}, [], None, "str", 1, {"model": 1}, {"model": None, "content": None}, {"content": "x" * 300000},
          {"amount": 10**30, "user_id": "x", "reason": "abcd"}, {"title": "\ud800"}, {"title": "a" * 100000}, {"enabled": "yes"},
          {"plan": ["pro"]}, {"archived": "no"}, {"user_id": {"a": 1}}, {"email": 5, "password": [1]}, {"email": "a@b.co", "password": "x" * 100000},
          {"token": 5}, {"token": "x" * 5000, "password": "correct-horse-battery"}, {"model": "openai:gpt-main", "content": "hi", "conversation_id": {"a": 1}},
          {"model": "openai:gpt-main", "content": "hi", "conversation_id": "x" * 500}, {"user_id": "x", "plan": "pro", "plan_days": 10**20},
          {"model_id": "nope", "enabled": True}]


def test_no_mutating_route_returns_500_on_malformed_body(env, monkeypatch):
    """Every POST/PATCH/DELETE under /api (except logout, webhook, account deletion) gets 23 malformed bodies, as an admin and anonymously.
    Routes are read from app/main.py so new routes are covered automatically."""
    src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text()
    routes = re.findall(r'R\("([^"]+)",\s*(\w+),\s*methods=\[([^\]]*)\]', src)
    assert len(routes) >= 20, "route discovery broke"
    app = make(env, monkeypatch, lambda r: ok_openai())
    bad, seen = [], collections.Counter()

    def run(c, anon):
        for path, _fn, ms in routes:
            if not path.startswith("/api/") or path in ("/api/auth/logout", "/api/billing/webhook") or path.startswith("/api/auth/") != anon:
                continue
            for m in re.findall(r'"(\w+)"', ms):
                if m in ("GET", "HEAD") or (m == "DELETE" and path == "/api/account"):
                    continue
                for b in BODIES:
                    r = c.c.request(m, re.sub(r"\{\w+\}", "x", path), content=json.dumps(b).encode("utf-8", "surrogatepass"),
                                    headers={"X-CSRF-Token": c.csrf or "", "content-type": "application/json"})
                    seen[r.status_code] += 1
                    # 501 from checkout is the documented "no payment provider configured" answer (app/billing.py), not an unhandled error
                    if r.status_code >= 500 and not (path == "/api/billing/checkout" and r.status_code == 501):
                        bad.append((m, path, str(b)[:30], r.status_code))

    with Client(app) as a:
        assert a.signup("admin@example.com").status_code == 201
        make_admin(app, "admin@example.com")
        run(a, False)
    with Client(app) as anon:
        run(anon, True)
    assert not bad, bad
    assert 401 not in seen or seen[401] < 20, f"authenticated fuzz did not reach handlers: {dict(seen)}"
    assert sum(seen.values()) > 400
