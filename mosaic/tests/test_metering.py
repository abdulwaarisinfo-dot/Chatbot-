"""Usage-based credits for chat and compare. Providers MOCKED at the HTTP layer; reservation, settlement and ledger are real.
Test price list (tests/fixtures/catalog.json): input $1.00, cached $0.10, output $2.00 per 1M tokens; flat price 3 credits;
credit = cost x 1.5 / $0.002 = cost_in_micro_usd x 0.00075 credits, rounded up."""
import json
import math

import httpx2 as httpx
from conftest import Client, balance, upgrade
from test_costs_retries import ledger, make, ok_openai, rows

LONG = "word " * 4_000           # 20,000 chars = the hard per-message cap (ChatBody.content); ~6,700 estimated tokens


def credits_for(micros):
    return max(1, math.ceil(micros * 0.00075 - 1e-9))


def start(env, monkeypatch, script, credits_=500, **env_over):
    monkeypatch.setenv("MAX_PROMPT_CHARS", "20000")
    for k, v in env_over.items():
        monkeypatch.setenv(k, v)
    app = make(env, monkeypatch, script)
    return app


def test_short_chat_still_costs_the_flat_price_and_unused_reserve_is_refunded(env, monkeypatch):
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "hello"}).status_code == 200
    assert balance(app, "a@example.com") == 97, "flat 3 credits, exactly as before usage-based pricing"
    kinds = [(r["kind"], r["amount"]) for r in ledger(app)]
    assert kinds[0] == ("reserve", -3) or kinds[0][0] == "reserve"
    net = sum(r["amount"] for r in ledger(app))
    assert net == -3


def test_long_premium_chat_is_charged_by_real_usage_not_the_flat_price(env, monkeypatch):
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=6000, completion=1000))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": LONG}).status_code == 200
    real = 6000 * 1.0 + 1000 * 2.0            # 8,000 micro-USD
    want = credits_for(real)                   # 6 credits, vs the old flat 3
    assert want == 6
    assert balance(app, "a@example.com") == 500 - want
    ue = rows(app, "SELECT credits, cost_micros FROM usage_events")[0]
    assert (ue["credits"], ue["cost_micros"]) == (want, 8_000)
    # the reserve was the WORST CASE (estimated input as cache writes + 1500 output tokens), so the charge never exceeds it
    reserve = -[r for r in ledger(app) if r["kind"] == "reserve"][0]["amount"]
    assert want <= reserve <= want + 6


def test_cached_input_lowers_the_charge_but_never_below_the_floor(env, monkeypatch):
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=6000, completion=1500, cached=4500))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": LONG}).status_code == 200
    real = 1_500 * 1.0 + 4_500 * 0.1 + 1_500 * 2.0   # 4,950 micro-USD
    assert balance(app, "a@example.com") == 500 - credits_for(real)
    assert credits_for(real) == 4 and credits_for(real) > 3


def test_insufficient_balance_for_the_worst_case_blocks_before_any_provider_call(env, monkeypatch):
    calls = []

    def script(r):
        calls.append(1)
        return ok_openai()
    app = start(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=5)
        r = c.post("/api/chat", {"model": "openai:gpt-main", "content": LONG})
    assert r.status_code == 402 and r.json()["error"]["code"] == "insufficient_credits"
    assert "can cost up to" in r.json()["error"]["message"]
    assert calls == [] and balance(app, "a@example.com") == 5 and ledger(app) == []


def test_provider_failure_refunds_the_whole_reserve(env, monkeypatch):
    app = start(env, monkeypatch, lambda r: httpx.Response(401, content=b"{}"))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=300)
        c.post("/api/chat", {"model": "openai:gpt-main", "content": LONG})
    assert balance(app, "a@example.com") == 300
    assert sum(r["amount"] for r in ledger(app)) == 0


def test_estimate_beyond_reserve_is_capped_never_overcharged(env, monkeypatch):
    """A vendor reporting far more tokens than we estimated must not charge the user above the amount reserved."""
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=2_000_000, completion=500))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "short"}).status_code == 200
    reserve = -[r for r in ledger(app) if r["kind"] == "reserve"][0]["amount"]
    assert balance(app, "a@example.com") == 500 - reserve


def test_floor_fraction_is_configurable_in_the_catalogue(env, monkeypatch, tmp_path):
    from pathlib import Path
    cat = json.loads((Path(__file__).parent / "fixtures" / "catalog.json").read_text())
    cat["economics"]["chat_floor_fraction"] = 0.5
    p = tmp_path / "c.json"
    p.write_text(json.dumps(cat))
    monkeypatch.setenv("CATALOG_PATH", str(p))
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": "hello"}).status_code == 200
    assert balance(app, "a@example.com") == 98, "ceil(3 x 0.5) = 2 credits"


def test_compare_charges_each_model_by_its_own_usage(env, monkeypatch):
    def script(r):
        return ok_openai(prompt=6000, completion=1000) if r.url.host == "api.openai.com" else \
            httpx.Response(200, content=b"data: " + json.dumps({"candidates": [{"content": {"parts": [{"text": "x"}]}}], "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 5}}).encode() + b"\n\n", headers={"content-type": "text/event-stream"})
    app = start(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=800)
        r = c.post("/api/compare", {"models": ["openai:gpt-main", "gemini:gemini-main"], "content": LONG})
        assert r.status_code == 200
    ue = {r["model"]: r["credits"] for r in rows(app, "SELECT model, credits FROM usage_events")}
    assert ue["openai:gpt-main"] == 6 and ue["gemini:gemini-main"] == 2, ue   # gemini flat price 2 is its floor; real cost is 1 credit
    assert balance(app, "a@example.com") == 800 - 6 - 2
    assert sum(r["amount"] for r in ledger(app)) == -(6 + 2)


def test_historical_ledger_rows_are_untouched(env, monkeypatch):
    app = start(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        c.post("/api/chat", {"model": "openai:gpt-main", "content": "one"})
        before = rows(app, "SELECT id,kind,amount,status FROM ledger ORDER BY id")
        c.post("/api/chat", {"model": "openai:gpt-main", "content": "two"})
        after = rows(app, "SELECT id,kind,amount,status FROM ledger ORDER BY id")
    assert after[:len(before)] == before, "ledger is append-only: earlier rows never change"
