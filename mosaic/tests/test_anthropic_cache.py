"""Anthropic prompt caching. ALL MOCKED (httpx2.MockTransport): proves our request shape and usage parsing against the
documented field names, NOT that the live API behaves this way. Live verification is BLOCKED on ANTHROPIC_API_KEY."""
import asyncio
import datetime as dt
import json

import httpx2 as httpx
import pytest

from app import pricing
from app.config import Settings
from app.providers.anthropic import Anthropic
from app.providers.base import ProviderError, Usage


def sse(*objs):
    return "".join(f"event: x\ndata: {json.dumps(o)}\n\n" for o in objs).encode()


def run(provider, system, messages):
    async def go():
        return [e async for e in provider.stream("claude-sonnet-5-5", system, messages, 1500)]
    return asyncio.run(go())


def make(opts, usage_start, usage_delta=None, seen=None):
    def handler(req):
        if seen is not None:
            seen.append(json.loads(req.content))
        return httpx.Response(200, content=sse(
            {"type": "message_start", "message": {"usage": usage_start}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
            {"type": "message_delta", "usage": usage_delta or {"output_tokens": 50}}))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Anthropic("k", client, 30, opts)


BIG = "x" * 20000
MSGS = [{"role": "user", "content": BIG}]
ON = {"prompt_cache": True, "cache_min_chars": 12000}


def test_breakpoint_on_last_message_when_enabled_and_large():
    seen = []
    run(make(ON, {"input_tokens": 10}, seen=seen), "sys", MSGS)
    last = seen[0]["messages"][-1]["content"]
    assert last == [{"type": "text", "text": BIG, "cache_control": {"type": "ephemeral"}}]
    assert MSGS[0]["content"] == BIG, "stored history must not be mutated"
    assert isinstance(seen[0]["system"], str)


@pytest.mark.parametrize("opts,msgs,why", [
    ({"prompt_cache": False, "cache_min_chars": 1}, MSGS, "disabled by config"),
    (ON, [{"role": "user", "content": "short"}], "below the size threshold"),
    ({}, MSGS, "no options at all (pre-caching behaviour)"),
])
def test_no_cache_control_when_not_applicable(opts, msgs, why):
    seen = []
    run(make(opts, {"input_tokens": 10}, seen=seen), "sys", msgs)
    assert "cache_control" not in json.dumps(seen[0]), why
    assert seen[0]["messages"] == msgs


def test_unstable_prefix_is_not_cached():
    seen = []
    p = make(ON, {"input_tokens": 10}, seen=seen)
    p.cache_prefix = False  # engine sets this for document chats (excerpts change every turn)
    run(p, "sys", MSGS)
    assert "cache_control" not in json.dumps(seen[0])


def test_usage_cache_creation_then_read():
    ev = run(make(ON, {"input_tokens": 21, "cache_creation_input_tokens": 9000, "cache_read_input_tokens": 0}), "s", MSGS)
    u = [e for e in ev if isinstance(e, Usage)][0]
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens, u.output_tokens) == (9021, 0, 9000, 50)
    ev = run(make(ON, {"input_tokens": 21, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 9000},
                  {"output_tokens": 70, "output_tokens_details": {"thinking_tokens": 30}}), "s", MSGS)
    u = [e for e in ev if isinstance(e, Usage)][0]
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens, u.output_tokens, u.reasoning_tokens) == (9021, 9000, 0, 70, 30)


def test_cost_of_write_then_read_on_sonnet(app_settings=None):
    cat = Settings().catalog()
    m = next(x for x in cat["models"] if x["id"] == "anthropic:sonnet-5-5")
    when = dt.datetime(2026, 12, 2, 12)
    r = pricing.resolve_rates(m, when, 9021)
    assert (r.input, r.cached_input, r.cache_write, r.output) == (2.0, 0.1, 2.5, 10.0)
    write = pricing.cost_micros(r, 9021, 0, 50, 9000)     # 21*2 + 9000*2.5 + 50*10
    read = pricing.cost_micros(r, 9021, 9000, 50, 0)      # 21*2 + 9000*0.1 + 50*10
    plain = pricing.cost_micros(r, 9021, 0, 50, 0)        # 9021*2 + 500
    assert (write, read, plain) == (22500 + 42 + 500, 900 + 42 + 500, 18042 + 500)
    assert write > plain > read, "a write costs MORE than no caching; only a later read pays it back"
    assert write + read < 2 * plain, "write + one read already beats two uncached turns"


def test_cost_never_negative_when_vendor_counts_overlap():
    r = pricing.resolve_rates({"pricing_versions": [{"input": 2.0, "cached_input": 0.1, "output": 10.0}]}, dt.datetime(2026, 12, 2), 4583)
    # OpenAI forum report: cached 3945 + write 4580 > prompt 4583 -> clamp, never bill a negative regular remainder
    c = pricing.cost_micros(r, 4583, 3945, 15, 4580)
    assert c == round(3945 * 0.1 + (4583 - 3945) * 2.5 + 15 * 10)
    assert pricing.cost_micros(r, 100, 500, 0, 500) == round(100 * 0.1)


def test_unknown_cache_write_price_defaults_to_1_25x_input():
    r = pricing.resolve_rates({"pricing_versions": [{"input": 2.0, "cached_input": 0.1, "output": 10.0}]}, dt.datetime(2026, 12, 2), 10)
    assert r.cache_write == 2.5


def test_provider_error_path_unchanged():
    def handler(req):
        return httpx.Response(401, content=b"{}")
    p = Anthropic("k", httpx.AsyncClient(transport=httpx.MockTransport(handler)), 30, ON)
    with pytest.raises(ProviderError) as e:
        run(p, "s", MSGS)
    assert e.value.retryable is False


# ---------- end to end through the real engine/ledger (provider HTTP mocked) ----------
def test_engine_records_cache_write_and_prices_it(env, monkeypatch):
    from conftest import Client
    from test_costs_retries import make, rows
    monkeypatch.setenv("PROVIDER_RETRY_BASE_S", "0")

    def script(req):
        return httpx.Response(200, content=sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 21, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 0}}},
            {"type": "content_block_delta", "delta": {"text": "ok"}},
            {"type": "message_delta", "usage": {"output_tokens": 50}}), headers={"content-type": "text/event-stream"})
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        assert c.post("/api/chat", {"model": "anthropic:claude-main", "content": "hello"}).status_code == 200
    pc = rows(app, "SELECT * FROM provider_calls")[0]
    ue = rows(app, "SELECT * FROM usage_events")[0]
    # test price list: input 1.00, cached 0.10, output 2.00, cache write defaults to 1.25 -> 21*1 + 4000*1.25 + 50*2
    assert (pc["input_tokens"], pc["cached_tokens"], pc["cache_write_tokens"], pc["output_tokens"], pc["cost_micros"]) == (4021, 0, 4000, 50, 5121)
    assert (ue["cache_write_tokens"], ue["cost_micros"]) == (4000, 5121)


def test_migration_5_is_additive_and_preserves_existing_rows(tmp_path):
    import sqlite3

    from app import db
    path = str(tmp_path / "m.db")
    db.migrate(path)
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=OFF")
    # rewind to a version-4 database (as every existing deployment is) holding a historical row
    for t in ("provider_calls", "usage_events"):
        c.execute(f"ALTER TABLE {t} DROP COLUMN cache_write_tokens")
    c.execute("PRAGMA user_version=4")
    c.execute("INSERT INTO usage_events(user_id,request_id,model,credits,status,created_at,cost_micros) VALUES ('u','r1','m',3,'complete',1,777)")
    c.commit()
    c.close()
    db.migrate(path)
    db.migrate(path)  # idempotent
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] >= 5
    assert c.execute("SELECT cost_micros, cache_write_tokens FROM usage_events WHERE request_id='r1'").fetchone() == (777, None)
    c.close()
