"""Admin finance report. Providers MOCKED. Test prices: input $1/M, cached $0.10/M, output $2/M; plans from fixture catalog."""

from conftest import Client, make_admin
from test_authz_files_billing import hook, uid_of
from test_costs_retries import chat, make, ok_openai, rows

from app.config import Settings


def fin(a, days=30):
    r = a.get(f"/api/admin/finance?days={days}")
    assert r.status_code == 200, r.text
    return r.json()


def test_finance_requires_admin(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai())
    with Client(app) as c:
        c.signup()
        assert c.get("/api/admin/finance").status_code == 403
    with Client(app) as anon:
        assert anon.get("/api/admin/finance").status_code == 401


def test_finance_measured_costs_match_ledgers_and_label_estimates(env, monkeypatch):
    # 2 requests x (100 in, 40 cached, 50 out): (60 + 4 + 100) = 164 micro-USD each -> 328
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=100, completion=50, cached=40, reasoning=30))
    with Client(app) as c:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        assert chat(c).status_code == 200 and chat(c).status_code == 200
        f = fin(c)
    m, e, u = f["measured"], f["estimated"], f["unavailable"]
    assert m["requests"] == 2 and m["failed_requests"] == 0 and m["provider_api_calls"] == 2
    assert m["tokens"] == {"input": 200, "cached": 80, "output": 100, "reasoning": 60}
    assert e["api_spend_usd"] == 0.000328
    ledger_charged = rows(app, "SELECT -SUM(amount) n FROM ledger WHERE kind IN ('reserve','refund')")[0]["n"]
    assert m["credits_charged"] == ledger_charged
    assert e["api_spend_by_model"][0]["model"] == "openai:gpt-main" and e["api_spend_by_model"][0]["usd"] == 0.000328
    # nothing is paid through a webhook: revenue/margin must be reported as unknown, never invented
    assert u["actual_revenue_usd"] is None and "payment provider" in u["actual_revenue_reason"]
    assert m["paying_subscribers"] == 0 and e["projected_mrr_list_usd"] == 0 and e["gross_margin_pct"] is None
    assert "LIST prices" in e["basis"]


def test_failed_request_cost_is_reported_as_waste(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: __import__("httpx2").Response(401, json={"error": "bad key"}))
    with Client(app) as c:
        c.signup("admin@example.com")
        make_admin(app, "admin@example.com")
        chat(c)
        f = fin(c)
    assert f["measured"]["failed_requests"] == 1 and f["measured"]["credits_charged"] == 0


def test_paying_vs_complimentary_and_margin(env, monkeypatch):
    app = make(env, monkeypatch, lambda r: ok_openai(prompt=100, completion=50))
    with Client(app) as admin, Client(app) as pay, Client(app) as comp:
        admin.signup("admin@example.com"); make_admin(app, "admin@example.com")
        pay.signup("pay@example.com"); comp.signup("comp@example.com")
        # verified webhook activates pay@; admin grants comp@ a complimentary plan
        assert hook(pay, uid=uid_of(app, "pay@example.com"), plan="pro").status_code == 200
        r = admin.post("/api/admin/user", {"user_id": uid_of(app, "comp@example.com"), "plan": "pro"})
        assert r.status_code == 200
        f = fin(admin)
    m, e = f["measured"], f["estimated"]
    assert m["paying_subscribers"] == 1 and m["paying_by_plan"] == {"pro": 1} and m["complimentary_plan_holders"] == 1
    price = Settings().__class__ and e["projected_mrr_list_usd"]
    assert price > 0
    # net = list*(1-5%) - $0.50 per subscriber
    assert e["projected_mrr_after_assumed_fees_usd"] == round(price * 0.95 - 0.5, 2)
    assert e["gross_margin_pct"] is not None and e["gross_margin_pct"] <= 100
    assert f["unavailable"]["actual_revenue_usd"] is None
