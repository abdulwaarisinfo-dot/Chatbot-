"""Per-user opt-out of Anthropic prompt caching. Provider MOCKED; asserts what is actually sent in the request body."""
import json

import httpx2 as httpx
from conftest import Client, sse, upgrade
from test_costs_retries import make

BIG = ("lorem ipsum dolor sit amet " * 600)[:16_000]


def script_factory(sent):
    def script(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, content=sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
            {"type": "content_block_delta", "delta": {"text": "ok"}},
            {"type": "message_delta", "usage": {"output_tokens": 5}}), headers={"content-type": "text/event-stream"})
    return script


def has_cache_control(body):
    return "cache_control" in json.dumps(body)


def go(c):
    return c.post("/api/chat", {"model": "anthropic:claude-main", "content": BIG})


def test_default_allows_caching_and_user_can_opt_out_and_back_in(env, monkeypatch):
    monkeypatch.setenv("MAX_PROMPT_CHARS", "20000")
    sent = []
    app = make(env, monkeypatch, script_factory(sent))
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=500)
        assert c.get("/api/me").json()["user"]["prompt_cache"] is True
        assert go(c).status_code == 200 and has_cache_control(sent[-1])
        assert c.patch("/api/me/preferences", {"prompt_cache": False}).status_code == 200
        assert c.get("/api/me").json()["user"]["prompt_cache"] is False
        assert go(c).status_code == 200 and not has_cache_control(sent[-1]), "opted out: no cache_control sent"
        assert c.patch("/api/me/preferences", {"prompt_cache": True}).status_code == 200
        assert go(c).status_code == 200 and has_cache_control(sent[-1])


def test_preference_is_per_user_and_needs_auth_csrf_and_valid_body(env, monkeypatch):
    app = make(env, monkeypatch, script_factory([]))
    with Client(app) as a, Client(app) as b, Client(app) as anon:
        a.signup("a@example.com"); b.signup("b@example.com")
        assert a.patch("/api/me/preferences", {"prompt_cache": False}).status_code == 200
        assert b.get("/api/me").json()["user"]["prompt_cache"] is True
        assert anon.c.patch("/api/me/preferences", json={"prompt_cache": False}).status_code == 401
        assert a.c.patch("/api/me/preferences", json={"prompt_cache": False}).status_code in (400, 403)  # no CSRF header
        assert a.patch("/api/me/preferences", {"prompt_cache": "maybe"}).status_code in (400, 422)
        assert a.patch("/api/me/preferences", {}).status_code in (400, 422)


def test_server_switch_still_disables_caching_for_everyone(env, monkeypatch):
    monkeypatch.setenv("MAX_PROMPT_CHARS", "20000")
    monkeypatch.setenv("ANTHROPIC_PROMPT_CACHE", "false")
    sent = []
    app = make(env, monkeypatch, script_factory(sent))
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=500)
        assert go(c).status_code == 200 and not has_cache_control(sent[-1])


def test_privacy_policy_discloses_caching_accurately(env, monkeypatch):
    app = make(env, monkeypatch, script_factory([]))
    with Client(app) as c:
        html = c.get("/privacy").text
    for needle in ("Prompt caching", "Anthropic", "5 minutes", "uploaded documents", "switch to turn Claude prompt caching off", "does not delete anything"):
        assert needle in html, needle
    assert "DRAFT" in html  # still marked for legal review
