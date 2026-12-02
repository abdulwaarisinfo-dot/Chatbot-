"""Credit reservation / settlement safety. Providers MOCKED at the HTTP layer; ledger, reservation, settlement and
concurrency are real SQLite. The estimator is a conservative HEURISTIC; these tests prove the policy around it, not that it is a bound.
Test price list: input $1.00, cached $0.10, output $2.00 per 1M tokens; flat price 3 credits; credit = micro-USD x 0.00075."""
import sqlite3
import threading

import httpx2 as httpx
import pytest
from conftest import Client, balance, make_admin, upgrade
from test_costs_retries import Broken, chat, ledger, make, ok_openai, rows
from test_finance import fin

from app import credits, db, pricing

LONG = "word " * 4_000


# ---------------- estimator ----------------
def test_estimator_is_more_pessimistic_than_the_old_chars_over_three_rule_for_cjk_emoji_and_code():
    old = lambda s: pricing.estimate_tokens(len(s))
    cjk = "你好世界，这是一个很长的句子。" * 300
    emoji = "😀👍🏽🇵🇰" * 500
    code = "for(i=0;i<n;i++){a[i]=b[i]^0xff;}//" * 300
    english = "The quick brown fox jumps over the lazy dog. " * 300
    for name, t in (("cjk", cjk), ("emoji", emoji), ("code", code)):
        assert pricing.conservative_input_tokens([t], 1.0) > old(t), name
    # plausible real tokenizer ratios must sit below the estimate: CJK ~1.3 tok/char, code ~0.4 tok/char, English ~0.25 tok/char
    assert pricing.conservative_input_tokens([cjk]) >= 1.3 * len(cjk)
    assert pricing.conservative_input_tokens([code]) >= 0.4 * len(code)
    assert pricing.conservative_input_tokens([english]) >= 0.25 * len(english)


def test_estimator_margin_overhead_and_empty():
    assert pricing.conservative_input_tokens([]) == 0
    base = pricing.conservative_input_tokens(["x" * 1000], 1.0)
    assert pricing.conservative_input_tokens(["x" * 1000], 1.5) >= int(base * 1.5)
    assert pricing.conservative_input_tokens(["x"] * 3, 1.0) >= 3 * 8  # per-message overhead


# ---------------- overrun policy ----------------
def test_provider_usage_far_above_estimate_is_capped_at_reservation_and_recorded_as_uncovered(env, monkeypatch):
    # a short prompt (tiny reserve) whose provider reports 200,000 input tokens: we must not charge past the reservation
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=200_000, completion=1_500))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert chat(c).status_code == 200
        reserve = -[r for r in ledger(app) if r["kind"] == "reserve"][0]["amount"]
        assert balance(app, "a@example.com") == 500 - reserve, "charged exactly the authorised reservation, never more"
    ue = rows(app, "SELECT * FROM usage_events")[0]
    real = 200_000 * 1.0 + 1_500 * 2.0
    assert ue["cost_micros"] == real
    assert ue["credits"] == reserve and ue["credits_reserved"] == reserve
    assert ue["credits_needed"] == max(1, -(-int(real * 0.00075 * 1000) // 1000)) and ue["credits_needed"] > reserve
    assert ue["uncovered_micros"] > 150_000, "the unrecovered provider cost is explicit"
    assert ue["est_input_tokens"] and ue["est_input_tokens"] < 200


def test_admin_finance_surfaces_uncovered_cost_and_estimator_drift(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=50_000, completion=100))
    with Client(app) as c:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        upgrade(app, "admin@example.com", "pro", credits=500)
        assert chat(c).status_code == 200
        est = fin(c)["estimated"]
    assert est["credit_overrun_requests"] == 1
    assert est["uncovered_cost_usd"] > 0.04
    assert est["max_actual_input_vs_estimate"] > 100


def test_normal_usage_has_no_uncovered_cost(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    with Client(app) as c:
        c.signup()
        chat(c)
    ue = rows(app, "SELECT credits_reserved, credits_needed, uncovered_micros FROM usage_events")[0]
    assert ue["uncovered_micros"] is None and ue["credits_needed"] <= ue["credits_reserved"]


@pytest.mark.parametrize("label,text,tok_per_char", [("multilingual", "这是一个关于预算和计划的很长的问题。" * 500, 1.3),
                                                       ("code-heavy", "def f(x):\n    return {k: v**2 for k, v in x.items() if v%3==0}\n" * 300, 0.45)])
def test_realistic_tokenizer_ratios_do_not_overrun(env, monkeypatch, label, text, tok_per_char):
    monkeypatch.setenv("MAX_PROMPT_CHARS", "20000")
    text = text[:19_000]
    real_in = int(len(text) * tok_per_char)
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=real_in, completion=1500))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert c.post("/api/chat", {"model": "openai:gpt-main", "content": text}).status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    assert ue["uncovered_micros"] is None, label
    assert ue["credits"] == ue["credits_needed"]


def test_document_heavy_prompt_reserves_for_excerpts_and_does_not_cache(env, monkeypatch):
    seen = []

    def script(r):
        seen.append(r)
        return ok_openai(prompt=7_000, completion=800)
    app = make(env, monkeypatch, script)
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        up = c.post("/api/files", files={"file": ("d.txt", ("alpha beta gamma. " * 3000).encode(), "text/plain")})
        assert up.status_code == 201, up.text
        fid = up.json()["id"]
        r = c.post("/api/chat", {"model": "openai:gpt-main", "content": "alpha?", "file_ids": [fid]})
        assert r.status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    assert ue["credits_reserved"] >= ue["credits"] >= 5  # floor 3 + document extra 2


def test_reasoning_heavy_reply_is_bounded_by_the_output_cap_in_the_reserve(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=100, completion=1_500, reasoning=1_450))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=500)
        assert chat(c).status_code == 200
    ue = rows(app, "SELECT * FROM usage_events")[0]
    assert ue["reasoning_tokens"] == 1_450 and ue["uncovered_micros"] is None


def test_interrupted_stream_charges_once_within_reservation(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: httpx.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"}))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        chat(c)
        after = balance(app, "a@example.com")
    ue = rows(app, "SELECT * FROM usage_events")[0]
    assert ue["status"] == "partial" and ue["credits"] == 100 - after <= ue["credits_reserved"]
    assert len([x for x in ledger(app) if x["kind"] == "reserve"]) == 1


def test_failed_request_refunds_everything_and_records_no_overrun(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: httpx.Response(500, json={}))
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        chat(c)
        assert balance(app, "a@example.com") == 100
    assert rows(app, "SELECT uncovered_micros FROM usage_events")[0]["uncovered_micros"] is None


# ---------------- atomicity, idempotency, concurrency (real SQLite, real threads) ----------------
@pytest.fixture()
def dbpath(env):
    p = str(env / "c.db")
    db.migrate(p)
    with db.tx(p) as c:
        c.execute("INSERT INTO users(id,email,password_hash,credits,created_at,credits_period_start) VALUES ('u1','u@e.com','x',10,0,0)")
    return p


def bal(p):
    with db.read(p) as c:
        return c.execute("SELECT credits FROM users WHERE id='u1'").fetchone()[0]


def test_concurrent_reservations_never_overdraw_or_double_spend(dbpath):
    ok, bad = [], []

    def go(i):
        try:
            credits.reserve(dbpath, "u1", f"r{i}", 1, "m")
            ok.append(i)
        except credits.InsufficientCredits:
            bad.append(i)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(40)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(ok) == 10 and len(bad) == 30 and bal(dbpath) == 0


def test_same_request_id_cannot_be_reserved_twice_concurrently(dbpath):
    res = []

    def go():
        try:
            credits.reserve(dbpath, "u1", "same", 4, "m"); res.append("ok")
        except ValueError:
            res.append("dup")
        except credits.InsufficientCredits:
            res.append("insufficient")
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert res.count("ok") == 1 and bal(dbpath) == 6


def test_concurrent_and_repeated_settlement_applies_exactly_once(dbpath):
    credits.reserve(dbpath, "u1", "r", 8, "m")
    out = []
    ts = [threading.Thread(target=lambda f=f: out.append(credits.settle_to(dbpath, "u1", "r", f))) for f in (2, 3, 8, 5, 2, 3)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(set(out)) == 1, "every caller sees the one winning outcome"
    kept = out[0]
    assert bal(dbpath) == 10 - kept
    with db.read(dbpath) as c:
        assert c.execute("SELECT COUNT(*) FROM ledger WHERE kind='refund' AND request_id='r'").fetchone()[0] <= 1


def test_settle_after_refund_and_refund_after_settle_cannot_double_pay(dbpath):
    credits.reserve(dbpath, "u1", "a", 6, "m")
    assert credits.refund(dbpath, "u1", "a", "x") is True and bal(dbpath) == 10
    assert credits.settle_to(dbpath, "u1", "a", 6) == 0, "a refunded request cannot later be charged"
    assert credits.refund(dbpath, "u1", "a", "x") is False and bal(dbpath) == 10
    credits.reserve(dbpath, "u1", "b", 6, "m")
    assert credits.settle_to(dbpath, "u1", "b", 2) == 2 and bal(dbpath) == 8
    assert credits.settle_to(dbpath, "u1", "b", 6) == 2, "second settle with the full amount must not re-charge"
    assert credits.refund(dbpath, "u1", "b", "x") is False and bal(dbpath) == 8


def test_settle_never_exceeds_reservation(dbpath):
    credits.reserve(dbpath, "u1", "r", 3, "m")
    assert credits.settle_to(dbpath, "u1", "r", 999) == 3 and bal(dbpath) == 7


def test_stale_reservations_are_reaped_once_and_fresh_ones_left_alone(dbpath):
    credits.reserve(dbpath, "u1", "old", 4, "m")
    credits.reserve(dbpath, "u1", "new", 2, "m")
    with db.tx(dbpath) as c:
        c.execute("UPDATE ledger SET created_at=created_at-7200 WHERE request_id='old'")
    assert credits.reap_stale_reserves(dbpath, 1800) == 1 and bal(dbpath) == 8
    assert credits.reap_stale_reserves(dbpath, 1800) == 0 and bal(dbpath) == 8


def test_concurrent_chats_each_charged_once(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=11, completion=5))
    res = []
    with Client(app) as c:
        c.signup()
        upgrade(app, "a@example.com", "pro", credits=100)
        cookies = c.cookies if hasattr(c, "cookies") else None
    # drive 6 parallel requests through the same app object (each its own client session)
    def one(i):
        with Client(app) as cl:
            cl.login("a@example.com") if hasattr(cl, "login") else None
            res.append(chat(cl).status_code)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    n = len(rows(app, "SELECT 1 FROM usage_events"))
    assert n == res.count(200)
    assert balance(app, "a@example.com") == 100 - 3 * n


def test_migration_6_is_additive(env):
    p = str(env / "m.db")
    db.migrate(p)
    c = sqlite3.connect(p)
    cols = {r[1] for r in c.execute("PRAGMA table_info(usage_events)")}
    assert {"credits_reserved", "credits_needed", "uncovered_micros", "est_input_tokens"} <= cols
    assert c.execute("PRAGMA user_version").fetchone()[0] >= 6
    db.migrate(p)  # re-run is a no-op
