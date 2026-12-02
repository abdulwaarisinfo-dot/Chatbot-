import threading

import conftest
from conftest import Client, balance, make_admin, parse_sse, upgrade

from app import db


def chat(c, model="openai:gpt-main", content="hi", **kw):
    r = c.post("/api/chat", {"model": model, "content": content, **kw})
    return r, (parse_sse(r.text) if r.status_code == 200 else [])


def test_models_only_listed_when_configured(app, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    with Client(app) as c:
        c.signup()
        ids = [m["id"] for m in c.get("/api/models").json()["models"]]
        assert "deepseek:deepseek-main" not in ids and "openai:gpt-main" in ids


def test_streaming_chat_persists_and_charges(app):
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        r, ev = chat(c)
        assert r.status_code == 200
        kinds = [e["event"] for e in ev]
        assert kinds[0] == "meta" and kinds.count("delta") >= 2 and kinds[-1] == "done"
        assert "".join(e["data"]["text"] for e in ev if e["event"] == "delta") == "openai says: hello"
        assert balance(app, "a@example.com") == start - 3
        cid = ev[0]["data"]["conversation_id"]
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        u = c.get("/api/usage").json()
        assert u["items"][0]["status"] == "complete" and u["items"][0]["input_tokens"] == 11


def test_model_switching_in_same_conversation(app):
    with Client(app) as c:
        c.signup()
        _, ev = chat(c)
        cid = ev[0]["data"]["conversation_id"]
        _, ev2 = chat(c, "anthropic:claude-main", "again", conversation_id=cid)
        assert "claude says" in "".join(e["data"]["text"] for e in ev2 if e["event"] == "delta")


def test_provider_failure_refunds_and_hides_internals(app):
    conftest.BEHAVIOUR["openai"] = "500"
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        r, ev = chat(c)
        assert ev[-1]["event"] == "error"
        assert "SECRET-XYZ" not in r.text and "boom" not in r.text
        assert balance(app, "a@example.com") == start            # fully refunded
        assert c.get("/api/usage").json()["items"][0]["status"] == "failed"


def test_timeout_rate_limit_and_empty_all_refund(app):
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        for mode, code in (("timeout", "timeout"), ("429", "rate_limited"), ("401", "unavailable"), ("empty", "empty")):
            conftest.BEHAVIOUR["openai"] = mode
            _, ev = chat(c)
            assert ev[-1]["event"] == "error" and ev[-1]["data"]["code"] == code, mode
        assert balance(app, "a@example.com") == start


def test_insufficient_credits_blocks_before_any_provider_call(app):
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "free", credits=2)
        r, _ = chat(c)                                           # costs 3
        assert r.status_code == 402 and r.json()["error"]["code"] == "insufficient_credits"
        assert balance(app, "a@example.com") == 2


def test_concurrent_requests_cannot_overspend(app):
    from app import credits
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "free", credits=10)
        uid = None
        with db.read(app.state.settings.db_path) as conn:
            uid = conn.execute("SELECT id FROM users").fetchone()[0]
        results = []

        def go(i):
            try:
                credits.reserve(app.state.settings.db_path, uid, f"req-{i}", 3, "m")
                results.append("ok")
            except credits.InsufficientCredits:
                results.append("no")
        ts = [threading.Thread(target=go, args=(i,)) for i in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert results.count("ok") == 3                          # 10 // 3, never more
        assert balance(app, "a@example.com") == 1


def test_reserve_and_refund_are_idempotent(app):
    from app import credits
    with Client(app) as c:
        c.signup()
        with db.read(app.state.settings.db_path) as conn:
            uid = conn.execute("SELECT id FROM users").fetchone()[0]
        p = app.state.settings.db_path
        before = balance(app, "a@example.com")
        credits.reserve(p, uid, "r1", 3, "m")
        try:
            credits.reserve(p, uid, "r1", 3, "m")
            assert False, "duplicate reserve must fail"
        except ValueError:
            pass
        assert credits.refund(p, uid, "r1", "x") is True
        assert credits.refund(p, uid, "r1", "x") is False        # no double refund
        assert balance(app, "a@example.com") == before


def test_free_plan_cannot_compare(app):
    with Client(app) as c:
        c.signup()
        r = c.post("/api/compare", {"models": ["openai:gpt-main", "anthropic:claude-main"], "content": "x"})
        assert r.status_code == 402 and r.json()["error"]["code"] == "upgrade_required"


def test_compare_partial_failure_and_independent_charging(app):
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        r = c.post("/api/compare", {"models": ["openai:gpt-main", "gemini:gemini-main", "anthropic:claude-main"], "content": "compare me"})
        assert r.status_code == 200
        ev = parse_sse(r.text)
        by = {}
        for e in ev:
            if e["event"] in ("done", "error"):
                by[e["data"]["model"]] = e["event"]
        assert by == {"openai:gpt-main": "done", "anthropic:claude-main": "done", "gemini:gemini-main": "error"}
        assert balance(app, "a@example.com") == 100 - 3 - 3        # gemini (2) refunded
        assert ev[-1]["event"] == "complete"
        cid = ev[0]["data"]["conversation_id"]
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        assert sorted(m["model"] for m in msgs if m["role"] == "assistant") == ["anthropic:claude-main", "openai:gpt-main"]


def test_compare_select_regenerate_and_synthesis(app):
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        r = c.post("/api/compare", {"models": ["openai:gpt-main", "anthropic:claude-main"], "content": "q?"})
        ev = parse_sse(r.text)
        gid, cid = ev[0]["data"]["group_id"], ev[0]["data"]["conversation_id"]
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        pick = [m for m in msgs if m["model"] == "openai:gpt-main"][0]
        assert c.post("/api/compare/select", {"message_id": pick["id"]}).status_code == 200
        # regenerate one model in place
        r2 = c.post("/api/compare", {"models": ["anthropic:claude-main"], "group_id": gid})
        assert r2.status_code == 200
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        assert len([m for m in msgs if m["model"] == "anthropic:claude-main"]) == 1
        before = balance(app, "a@example.com")
        s = c.post("/api/synthesize", {"group_id": gid})
        assert s.status_code == 200
        sev = parse_sse(s.text)
        assert sev[-1]["event"] == "done" and sev[0]["data"]["synthesis"] is True
        assert before - balance(app, "a@example.com") == 1        # metered: cheapest model's real cost (21 micro-USD) -> 1 credit; see tests/test_costs_retries.py


def test_synthesis_needs_two_responses(app):
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        r = c.post("/api/compare", {"models": ["openai:gpt-main", "gemini:gemini-main"], "content": "q?"})  # gemini fails
        gid = parse_sse(r.text)[0]["data"]["group_id"]
        assert c.post("/api/synthesize", {"group_id": gid}).status_code == 422


def test_prompt_length_and_validation(app):
    with Client(app) as c:
        c.signup()
        assert chat(c, content="x" * 9000)[0].status_code == 413
        assert chat(c, content="   ")[0].status_code == 422
        assert chat(c, model="nope:model")[0].status_code == 400
        assert c.post("/api/chat", {"model": 5}).status_code == 422


def test_regenerate_replaces_last_answer(app):
    with Client(app) as c:
        c.signup()
        _, ev = chat(c)
        cid = ev[0]["data"]["conversation_id"]
        r = c.post("/api/chat", {"model": "anthropic:claude-main", "conversation_id": cid, "regenerate": True})
        assert r.status_code == 200
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant"] and msgs[1]["model"] == "anthropic:claude-main"


def test_admin_can_disable_model(app):
    with Client(app) as c, Client(app) as u:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        u.signup("u@example.com")
        assert c.post("/api/admin/model", {"model_id": "openai:gpt-main", "enabled": False}).status_code == 200
        assert chat(u)[0].status_code == 400


def test_dated_credit_schedule_applies(env, tmp_path, monkeypatch):
    import json

    from app import db
    from app.config import Settings
    from app.providers import registry
    cat = json.load(open(env.parent / "x") if False else open(__import__("pathlib").Path(__file__).parent / "fixtures" / "catalog.json"))
    cat["models"][0]["credits"] = 3
    cat["models"][0]["credits_schedule"] = [{"from": "2000-01-01", "credits": 9}, {"from": "2999-01-01", "credits": 99}]
    f = tmp_path / "cat.json"; f.write_text(json.dumps(cat))
    monkeypatch.setenv("CATALOG_PATH", str(f))
    s = Settings(); db.migrate(s.db_path)
    first = next(m for m in registry.model_catalog(s) if m["id"] == cat["models"][0]["id"])
    assert first["credits"] == 9   # past step applied, future step ignored
