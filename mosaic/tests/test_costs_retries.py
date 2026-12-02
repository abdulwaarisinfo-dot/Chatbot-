"""Cost capture, retries, partial failures and usage-based synthesis. Providers are MOCKED at the HTTP layer; the
credit/ledger/cost code under test is real. Expected numbers use the TEST price list in tests/fixtures/catalog.json:
input $1.00, cached input $0.10, output $2.00 per 1M tokens, so cost in micro-USD = in*1 + cached*0.1 + out*2."""

import httpx2 as httpx
import pytest
from conftest import Client, balance, parse_sse, sse, upgrade

from app.config import Settings
from app.main import create_app


def rows(app, sql, *a):
    from app import db as _db
    c = _db.connect(app.state.settings.db_path)  # backend-neutral: SQLite file or MongoDB URI
    try:
        return [dict(r) for r in c.execute(sql, a)]
    finally:
        c.close()


def make(env, monkeypatch, script):
    monkeypatch.setenv("PROVIDER_RETRY_BASE_S", "0")
    return create_app(Settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(script)))


def prov_of(request):
    return {"api.openai.com": "openai", "api.anthropic.com": "anthropic", "generativelanguage.googleapis.com": "gemini", "api.deepseek.com": "deepseek"}[request.url.host]


def ok_openai(prompt=11, completion=5, cached=None, reasoning=None, text=("hi ", "there")):
    u = {"prompt_tokens": prompt, "completion_tokens": completion}
    if cached is not None:
        u["prompt_tokens_details"] = {"cached_tokens": cached}
    if reasoning is not None:
        u["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    chunks = [{"choices": [{"delta": {"content": t}}]} for t in text] + [{"choices": [], "usage": u}]
    return httpx.Response(200, content=sse(*chunks) + b"data: [DONE]\n\n", headers={"content-type": "text/event-stream"})


def chat(c, model="openai:gpt-main"):
    return c.post("/api/chat", {"model": model, "content": "hello"})


def ledger(app, uid_email="a@example.com"):
    return rows(app, "SELECT kind,amount,status,note FROM ledger WHERE user_id=(SELECT id FROM users WHERE email=?) AND kind IN ('reserve','refund') ORDER BY id", uid_email)


# ---------- 1/2: token breakdown + cost per vendor ----------
def test_openai_breakdown_and_cost(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=100, completion=50, cached=40, reasoning=30))
    with Client(app) as c:
        c.signup()
        assert chat(c).status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    # (100-40)*1.00 + 40*0.10 + 50*2.00 = 60 + 4 + 100 = 164 micro-USD
    assert (ue["input_tokens"], ue["cached_tokens"], ue["output_tokens"], ue["reasoning_tokens"], ue["cost_micros"], ue["api_calls"], ue["cost_estimated"]) == (100, 40, 50, 30, 164, 1, 0)
    pc = rows(app, "SELECT * FROM provider_calls")[0]
    assert pc["cost_micros"] == 164 and pc["status"] == "ok" and pc["pricing_version"] == "legacy" and pc["peak"] == 0


def test_anthropic_cache_and_thinking_breakdown(env, monkeypatch):
    def script(r):
        raw = sse({"type": "message_start", "message": {"usage": {"input_tokens": 9, "cache_read_input_tokens": 4}}},
                  {"type": "content_block_delta", "delta": {"text": "hello"}},
                  {"type": "message_delta", "usage": {"output_tokens": 6, "output_tokens_details": {"thinking_tokens": 2}}})
        return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        assert chat(c, "anthropic:claude-main").status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    # input total = 9 uncached + 4 cache-read = 13; cost = 9*1 + 4*0.1 + 6*2 = 9 + 0.4 + 12 = 21.4 -> 21
    assert (ue["input_tokens"], ue["cached_tokens"], ue["output_tokens"], ue["reasoning_tokens"], ue["cost_micros"]) == (13, 4, 6, 2, 21)


def test_gemini_thinking_tokens_are_added_to_output(env, monkeypatch):
    def script(r):
        raw = sse({"candidates": [{"content": {"parts": [{"text": "gem"}]}}],
                   "usageMetadata": {"promptTokenCount": 20, "cachedContentTokenCount": 8, "candidatesTokenCount": 5, "thoughtsTokenCount": 7}})
        return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        assert chat(c, "gemini:gemini-main").status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    # output = 5 + 7 thoughts = 12; cost = 12*1 + 8*0.1 + 12*2 = 12 + 0.8 + 24 = 36.8 -> 37
    assert (ue["input_tokens"], ue["cached_tokens"], ue["output_tokens"], ue["reasoning_tokens"], ue["cost_micros"]) == (20, 8, 12, 7, 37)


# ---------- 5: retries never double charge ----------
def test_retry_succeeds_and_charges_once(env, monkeypatch):
    n = {"k": 0}

    def script(r):
        n["k"] += 1
        return httpx.Response(503, json={}) if n["k"] < 3 else ok_openai()
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        r = chat(c)
        assert parse_sse(r.text)[-1]["event"] == "done"
        assert balance(app, "a@example.com") == start - 3                     # charged exactly once
    assert [x["kind"] for x in ledger(app)] == ["reserve"]                     # one reserve, no refund
    calls = rows(app, "SELECT attempt,status,error_code,cost_micros FROM provider_calls ORDER BY attempt")
    assert [(x["attempt"], x["status"]) for x in calls] == [(1, "failed"), (2, "failed"), (3, "ok")]
    assert calls[0]["cost_micros"] == 0 and calls[2]["cost_micros"] == 21      # 11*1 + 5*2
    ue = rows(app, "SELECT api_calls,cost_micros,credits FROM usage_events")
    assert ue == [{"api_calls": 3, "cost_micros": 21, "credits": 3}] and n["k"] == 3


def test_retries_exhausted_refunds_everything(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: httpx.Response(503, json={}))
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        assert parse_sse(chat(c).text)[-1]["event"] == "error"
        assert balance(app, "a@example.com") == start
    assert [x["kind"] for x in ledger(app)] == ["reserve", "refund"]
    assert len(rows(app, "SELECT 1 FROM provider_calls")) == 3
    assert rows(app, "SELECT status,credits,api_calls,cost_micros FROM usage_events") == [{"status": "failed", "credits": 3, "api_calls": 3, "cost_micros": 0}]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_non_retryable_errors_are_not_retried(env, monkeypatch, status):
    app = make(env, monkeypatch, lambda r: httpx.Response(status, json={}))
    with Client(app) as c:
        c.signup()
        chat(c)
    assert len(rows(app, "SELECT 1 FROM provider_calls")) == 1


def test_timeouts_are_retried_then_refunded(env, monkeypatch):
    def script(r):
        raise httpx.ReadTimeout("slow", request=r)
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        ev = parse_sse(chat(c).text)
        assert ev[-1]["data"]["code"] == "timeout" and balance(app, "a@example.com") == start
    assert len(rows(app, "SELECT 1 FROM provider_calls")) == 3


# ---------- 6: partial streaming failure ----------
class Broken(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield sse({"choices": [{"delta": {"content": "partial answer "}}]})
        raise httpx.ReadError("connection reset")


def test_mid_stream_failure_keeps_partial_charges_once_estimates_cost_no_retry(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: httpx.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"}))
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        ev = parse_sse(chat(c).text)
        assert ev[-1]["event"] == "error" and ev[-1]["data"]["partial_saved"] is True
        assert balance(app, "a@example.com") == start - 3                      # user received text => paid, once
        cid = ev[0]["data"]["conversation_id"]
        msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
        assert msgs[-1]["status"] == "partial" and "partial answer" in msgs[-1]["content"]
    calls = rows(app, "SELECT status,cost_estimated,cost_micros FROM provider_calls")
    assert len(calls) == 1 and calls[0]["status"] == "partial" and calls[0]["cost_estimated"] == 1 and calls[0]["cost_micros"] > 0
    assert [x["kind"] for x in ledger(app)] == ["reserve"]


def test_empty_response_with_usage_is_refunded_but_cost_is_recorded(env, monkeypatch):
    # e.g. a reasoning model burned the whole output cap on thinking and returned no text: user pays nothing, WE pay the vendor.
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=10, completion=1500, reasoning=1500, text=()))
    with Client(app) as c:
        c.signup()
        start = balance(app, "a@example.com")
        assert parse_sse(chat(c).text)[-1]["data"]["code"] == "empty"
        assert balance(app, "a@example.com") == start
    ue = rows(app, "SELECT cost_micros,reasoning_tokens,status FROM usage_events")[0]
    assert ue == {"cost_micros": 10 + 3000, "reasoning_tokens": 1500, "status": "failed"}   # 10*1 + 1500*2


# ---------- 3/4: synthesis is metered; compare accounts for every call ----------
def ok_anthropic(inp=9, out=4):
    raw = sse({"type": "message_start", "message": {"usage": {"input_tokens": inp}}},
              {"type": "content_block_delta", "delta": {"text": "claude says hello"}},
              {"type": "message_delta", "usage": {"output_tokens": out}})
    return httpx.Response(200, content=raw, headers={"content-type": "text/event-stream"})


def fake_by_provider(request):
    p = prov_of(request)
    if p == "gemini":
        return httpx.Response(500, json={})
    return ok_anthropic() if p == "anthropic" else ok_openai()


def test_synthesis_trues_up_to_real_cost_and_refunds_difference(env, monkeypatch):
    app = make(env, monkeypatch, fake_by_provider)
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        ev = parse_sse(c.post("/api/compare", {"models": ["openai:gpt-main", "anthropic:claude-main"], "content": "q?"}).text)
        gid = ev[0]["data"]["group_id"]
        before = balance(app, "a@example.com")
        s = parse_sse(c.post("/api/synthesize", {"group_id": gid}).text)
        reserved = s[0]["data"]["reserved"]
        charged = s[-1]["data"]["charged"]
        assert s[-1]["event"] == "done" and reserved > charged >= 1
        assert before - balance(app, "a@example.com") == charged
    # real cost of the synth call: 11*1 + 5*2 = 21 micro-USD -> 21e-6*1.5/0.002 = 0.016 -> 1 credit (min 1)
    assert charged == 1
    led = rows(app, "SELECT kind,amount FROM ledger WHERE model='deepseek:deepseek-main' ORDER BY id")
    assert led == [{"kind": "reserve", "amount": -reserved}, {"kind": "refund", "amount": reserved - 1}]
    # the selected model (cheapest = deepseek-main), not a flat number, determined the price:
    assert rows(app, "SELECT model,credits,cost_micros FROM usage_events WHERE credits=1 AND model='deepseek:deepseek-main'") == [{"model": "deepseek:deepseek-main", "credits": 1, "cost_micros": 21}]


def test_synthesis_charge_never_exceeds_reservation(env, monkeypatch):
    # vendor reports far more usage than we estimated; the user must still never pay more than the reserved bound.
    def script(r):
        return ok_openai(prompt=11, completion=1_000_000) if r.url.host == "api.deepseek.com" else fake_by_provider(r)
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        gid = parse_sse(c.post("/api/compare", {"models": ["openai:gpt-main", "anthropic:claude-main"], "content": "q?"}).text)[0]["data"]["group_id"]
        before = balance(app, "a@example.com")
        s = parse_sse(c.post("/api/synthesize", {"group_id": gid}).text)
        assert s[-1]["data"]["charged"] == s[0]["data"]["reserved"]
        assert before - balance(app, "a@example.com") == s[0]["data"]["reserved"]
    cost = rows(app, "SELECT cost_micros FROM usage_events WHERE model='deepseek:deepseek-main'")[0]["cost_micros"]
    assert cost > 2_000_000          # our real cost is recorded in full even though the user's charge was capped


def test_compare_synth_every_call_is_accounted(env, monkeypatch):
    app = make(env, monkeypatch, fake_by_provider)         # gemini always 500 => 3 attempts, refunded
    with Client(app) as c:
        c.signup(); upgrade(app, "a@example.com", "pro", credits=100)
        ev = parse_sse(c.post("/api/compare", {"models": ["openai:gpt-main", "anthropic:claude-main", "gemini:gemini-main"], "content": "q?"}).text)
        gid = ev[0]["data"]["group_id"]
        assert sorted(e["data"]["model"] if "model" in e["data"] else "" for e in ev if e["event"] == "error")  # gemini surfaced as an error event
        parse_sse(c.post("/api/synthesize", {"group_id": gid}).text)
    calls = rows(app, "SELECT model,status FROM provider_calls ORDER BY id")
    by_model = {}
    for x in calls:
        by_model.setdefault(x["model"], []).append(x["status"])
    assert by_model["openai:gpt-main"] == ["ok"] and by_model["anthropic:claude-main"] == ["ok"]
    assert by_model["gemini:gemini-main"] == ["failed", "failed", "failed"]            # retries all recorded
    assert by_model["deepseek:deepseek-main"] == ["ok"]                                # the synthesis call
    # every provider call is reflected in exactly one usage_event and the totals agree
    assert rows(app, "SELECT SUM(cost_micros) s, SUM(api_calls) n FROM usage_events") == rows(app, "SELECT SUM(cost_micros) s, COUNT(*) n FROM provider_calls")
    # credits: ledger net equals what usage_events say was charged
    net = -sum(r["amount"] for r in rows(app, "SELECT amount FROM ledger WHERE kind IN ('reserve','refund')"))
    assert net == rows(app, "SELECT SUM(credits) s FROM usage_events WHERE status IN ('complete','stopped','partial')")[0]["s"]


def test_cancel_after_output_is_recorded_as_estimated_cancelled_call(env, monkeypatch):
    import asyncio

    from app import credits, db, engine
    from app.providers.base import Delta
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup()
    s = app.state.settings
    uid = rows(app, "SELECT id FROM users")[0]["id"]
    app.state.inflight = {}
    model = {"id": "openai:gpt-main", "provider": "openai", "model_name": "m", "credits": 3,
             "pricing_versions": [{"effective_from": None, "input": 1.0, "cached_input": 0.1, "output": 2.0}]}
    cid = db.new_id()
    with db.tx(s.db_path) as cx:
        cx.execute("INSERT INTO conversations(id,user_id,project_id,title,starred,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", (cid, uid, None, "t", 0, 1, 1))

    class Slow:
        async def stream(self, *a):
            yield Delta("x" * 30)
            await asyncio.sleep(30)

    async def run():
        monkeypatch.setattr(engine, "build_provider", lambda *a: Slow())
        await asyncio.to_thread(credits.reserve, s.db_path, uid, "rid-cancel", 3, model["id"])
        g = engine.generate(app, uid, model, "sys", [{"role": "user", "content": "y" * 30}], request_id="rid-cancel", conversation_id=cid)
        await g.__anext__()
        await g.aclose()
    asyncio.run(run())
    pc = rows(app, "SELECT status,cost_estimated,input_tokens,output_tokens,cost_micros FROM provider_calls WHERE request_id='rid-cancel'")
    # estimate: input (3+30 chars)/3 = 11 tokens, output 30/3 = 10 tokens => 11*1 + 10*2 = 31 micro-USD
    assert pc == [{"status": "cancelled", "cost_estimated": 1, "input_tokens": 11, "output_tokens": 10, "cost_micros": 31}]
