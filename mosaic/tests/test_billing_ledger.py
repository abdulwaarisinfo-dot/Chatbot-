"""Billing events, ledger completeness, reconciliation, streaming integrity, v9 schema migration. SQLite + tests/fakemongo.py (MOCK). No payment vendor is involved:
events are signed with the provider-independent contract (app/billing.py)."""
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, balance, sign
from test_costs_retries import make, ok_openai

from app import billing, credits, db, integrity, mongo_sql
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "b.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    return make(env, monkeypatch, lambda r: ok_openai())


def uid(app, email="a@example.com"):
    with db.read(app.state.settings.db_path) as c:
        return c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()[0]


def fire(cl, typ, event_id, user, plan="pro", period_days=30, original=None, ts=None, secret="whsec_test", reason=None, sub="sub_main_01"):
    """`original` is the event id of the activation whose payment (pay_<event id>) a refund/chargeback refers to."""
    body = {"event_id": event_id, "type": typ, "user_id": user, "plan": plan, "period_end": int(time.time()) + period_days * 86400,
            "timestamp": ts or int(time.time()), "payment_id": f"pay_{original or event_id}", "subscription_id": sub}
    if reason:
        body["reason"] = reason
    raw, sig = sign(body, secret)
    return cl.c.post("/api/billing/webhook", content=raw, headers={"X-Signature": sig, "content-type": "application/json"})


def rows(app, sql, args=()):
    with db.read(app.state.settings.db_path) as c:
        return [tuple(r) for r in c.execute(sql, args)]


def plan_of(app, email="a@example.com"):
    return rows(app, "SELECT plan, plan_expires_at, plan_source FROM users WHERE email=?", (email,))[0]


def reconciled(app):
    with db.read(app.state.settings.db_path) as c:
        return integrity.reconcile_balances(c)


@pytest.fixture
def user(app):
    cl = Client(app)
    cl.__enter__()
    cl.signup()
    yield cl, uid(app)
    cl.__exit__()


# ---------------------------------------------------------------- activation / renewal
def test_activation_grants_credits_once_and_every_event_is_audited_in_the_same_transaction(app, user):
    cl, u = user
    before = balance(app, "a@example.com")
    assert fire(cl, "subscription.activated", "evt_act_0001", u).status_code == 200
    assert fire(cl, "subscription.activated", "evt_act_0001", u).json().get("duplicate") is True
    assert balance(app, "a@example.com") == before + 600 and plan_of(app)[0] == "pro" and plan_of(app)[2] == "payment"
    assert rows(app, "SELECT COUNT(*) FROM ledger WHERE request_id=?", ("grant:pay_evt_act_0001",))[0][0] == 1
    assert rows(app, "SELECT COUNT(*) FROM audit_log WHERE action='webhook:subscription.activated'")[0][0] == 1
    assert reconciled(app) == []


def test_renewal_is_a_new_event_and_grants_again_but_the_same_renewal_never_twice(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    b = balance(app, "a@example.com")
    for _ in range(3):  # a real renewal is for the NEXT period and carries its own payment id
        fire(cl, "subscription.renewed", "evt_ren_0001", u, period_days=60)
    assert balance(app, "a@example.com") == b + 600


def test_concurrent_deliveries_of_one_event_grant_exactly_once(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    out = []
    ts = [threading.Thread(target=lambda: out.append(fire(cl, "subscription.activated", "evt_race_001", u).status_code)) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert set(out) == {200} and balance(app, "a@example.com") == b + 600
    assert rows(app, "SELECT COUNT(*) FROM ledger WHERE kind='grant' AND request_id=?", ("grant:pay_evt_race_001",))[0][0] == 1


# ---------------------------------------------------------------- cancellation, failure
def test_cancel_at_period_end_keeps_paid_access_until_the_period_ends(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u, period_days=30)
    fire(cl, "subscription.cancel_at_period_end", "evt_cap_0001", u, period_days=10)
    plan, exp, _ = plan_of(app)
    assert plan == "pro" and exp - time.time() < 11 * 86400
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET plan_expires_at=? WHERE id=?", (int(time.time()) - 5, u))
    assert cl.get("/api/me").json()["user"]["plan"] == "free"  # lapse after the paid period


def test_immediate_cancellation_downgrades_now_and_keeps_credits_that_were_paid_for(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    b = balance(app, "a@example.com")
    fire(cl, "subscription.canceled", "evt_can_0001", u)
    assert plan_of(app)[0] == "free" and balance(app, "a@example.com") == b


def test_failed_payment_changes_nothing_but_is_audited(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    b, p = balance(app, "a@example.com"), plan_of(app)
    assert fire(cl, "payment.failed", "evt_fail_001", u, reason="card_declined").status_code == 200
    assert balance(app, "a@example.com") == b and plan_of(app) == p
    assert "card_declined" in rows(app, "SELECT detail FROM audit_log WHERE action='webhook:payment.failed'")[0][0]


# ---------------------------------------------------------------- refunds and chargebacks
def test_refund_claws_back_the_grant_and_downgrades_a_paid_plan(app, user):
    cl, u = user
    start = balance(app, "a@example.com")
    fire(cl, "subscription.activated", "evt_act_0001", u)
    r = fire(cl, "payment.refunded", "evt_ref_0001", u, original="evt_act_0001")
    assert r.status_code == 200 and r.json()["reversed"] == 600 and r.json()["shortfall"] == 0
    assert balance(app, "a@example.com") == start and plan_of(app)[0] == "free"
    assert rows(app, "SELECT amount FROM ledger WHERE kind='reversal'") == [(-600,)]
    assert reconciled(app) == []


def test_clawback_is_clamped_at_the_balance_and_the_shortfall_is_recorded_never_a_negative_balance(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    with db.tx(app.state.settings.db_path) as c:   # the user spent most of it: use the real ledger path
        pass
    credits.reserve(app.state.settings.db_path, u, "spent-1", 500, "m")
    cl_balance = balance(app, "a@example.com")
    r = fire(cl, "payment.chargeback", "evt_cb_00001", u, original="evt_act_0001")
    assert r.json()["reversed"] == cl_balance and r.json()["shortfall"] == 600 - cl_balance
    assert balance(app, "a@example.com") == 0
    assert "shortfall" in rows(app, "SELECT detail FROM audit_log WHERE action='webhook:payment.chargeback'")[0][0]
    assert reconciled(app) == []


def test_refund_then_chargeback_for_the_same_payment_reverses_only_once(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    fire(cl, "payment.refunded", "evt_ref_0001", u, original="evt_act_0001")
    r = fire(cl, "payment.chargeback", "evt_cb_00001", u, original="evt_act_0001")
    assert r.json().get("ignored") == "already_reversed"
    assert rows(app, "SELECT COUNT(*) FROM ledger WHERE kind='reversal'")[0][0] == 1 and reconciled(app) == []


def test_reversal_for_an_unknown_or_foreign_original_is_ignored_safely(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    assert fire(cl, "payment.refunded", "evt_ref_0001", u, original="evt_nothing_1").json()["ignored"] == "unknown_payment"
    assert balance(app, "a@example.com") == b
    c2 = Client(app); c2.__enter__(); c2.signup("other@example.com"); other = uid(app, "other@example.com")
    fire(c2, "subscription.activated", "evt_act_0002", other)
    assert fire(cl, "payment.refunded", "evt_ref_0003", u, original="evt_act_0002").json()["ignored"] == "unknown_payment"  # another user's payment
    assert plan_of(app, "other@example.com")[0] == "pro"
    c2.__exit__()


def test_admin_comp_plan_is_not_downgraded_by_a_payment_reversal(app, user):
    cl, u = user
    fire(cl, "subscription.activated", "evt_act_0001", u)
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET plan_source='admin' WHERE id=?", (u,))
    fire(cl, "payment.refunded", "evt_ref_0001", u, original="evt_act_0001")
    assert plan_of(app)[0] == "pro"  # the comp stays; only the credits are clawed back


def test_bad_signature_stale_and_malformed_events_are_rejected_and_change_nothing(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    assert fire(cl, "subscription.activated", "evt_bad_0001", u, secret="nope").status_code == 401
    assert fire(cl, "subscription.activated", "evt_old_0001", u, ts=int(time.time()) - 3600).status_code == 400
    raw, sig = sign({"event_id": "evt_mal_0001", "type": "payment.exploded", "user_id": u, "timestamp": int(time.time())})
    assert cl.c.post("/api/billing/webhook", content=raw, headers={"X-Signature": sig}).status_code == 422
    assert balance(app, "a@example.com") == b and rows(app, "SELECT COUNT(*) FROM webhook_events")[0][0] == 0


def test_a_failing_event_leaves_no_partial_effect(app, user, monkeypatch):
    """Atomicity: the grant, plan change, dedupe row and audit row commit together or not at all."""
    cl, u = user
    b = balance(app, "a@example.com")
    monkeypatch.setattr(billing, "_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit store down")))
    assert fire(cl, "subscription.activated", "evt_atom_001", u).status_code == 500
    assert balance(app, "a@example.com") == b and plan_of(app)[0] == "free"
    assert rows(app, "SELECT COUNT(*) FROM webhook_events")[0][0] == 0, "not marked processed, so the provider's retry will apply it"


# ---------------------------------------------------------------- checkout abstraction
def test_checkout_is_a_clear_501_without_a_provider_and_https_only_with_one(app, user, monkeypatch):
    cl, u = user
    assert cl.post("/api/billing/checkout", {"plan": "pro"}).status_code == 501

    class Fake:
        name = "fake-sandbox"
        urls = ["https://pay.example/c/1", "http://insecure.example/c/2"]

        def verify_and_parse(self, raw, headers, secret):
            raise billing.BillingError(401, "bad_signature", "x")

        def create_checkout(self, *, user_id, plan, success_url, cancel_url):
            assert user_id == u and plan == "pro" and success_url.endswith("/app?billing=success")
            return self.urls.pop(0)
    billing.register_provider(Fake())
    monkeypatch.setenv("BILLING_PROVIDER", "fake-sandbox")
    assert cl.post("/api/billing/checkout", {"plan": "pro"}).json() == {"url": "https://pay.example/c/1"}
    assert cl.post("/api/billing/checkout", {"plan": "pro"}).status_code == 502
    assert cl.post("/api/billing/checkout", {"plan": "enterprise"}).status_code == 422
    billing._PROVIDERS.pop("fake-sandbox")


# ---------------------------------------------------------------- ledger completeness
def test_ledger_sum_equals_balance_through_grants_reserves_refunds_adjustments_expiry_and_reset(app, user):
    cl, u = user
    p = app.state.settings.db_path
    fire(cl, "subscription.activated", "evt_act_0001", u)
    credits.reserve(p, u, "r1", 10, "m"); credits.refund(p, u, "r1", "x")
    credits.reserve(p, u, "r2", 40, "m"); credits.settle_to(p, u, "r2", 15)
    credits.grant(p, u, "admin:one", -5, "admin_adjust", "goodwill reversal")
    credits.grant(p, u, "admin:two", 7, "admin_adjust", "goodwill")
    assert reconciled(app) == []
    with db.tx(p) as c:
        c.execute("UPDATE users SET credits_period_start=? WHERE id=?", (int(time.time()) - 31 * 86400, u))
    assert cl.get("/api/me").json()["user"]["credits"] == 600 and reconciled(app) == []
    assert rows(app, "SELECT COUNT(*) FROM ledger WHERE kind='period_expire'")[0][0] == 1


def test_negative_admin_adjustment_is_clamped_and_the_ledger_records_what_was_applied(app, user):
    cl, u = user
    p = app.state.settings.db_path
    bal = balance(app, "a@example.com")
    assert credits.grant(p, u, "admin:big", -(bal + 1000), "admin_adjust", "claw back")
    assert balance(app, "a@example.com") == 0
    amount, note = rows(app, "SELECT amount, note FROM ledger WHERE request_id='admin:big'")[0]
    assert amount == -bal and "clamped" in note and reconciled(app) == []


def test_reconcile_detects_a_balance_changed_outside_the_ledger(app, user):
    cl, u = user
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET credits=credits+99 WHERE id=?", (u,))
    bad = reconciled(app)
    assert bad and bad[0]["user_id"] == u and bad[0]["balance"] - bad[0]["ledger_sum"] == 99


# ---------------------------------------------------------------- streaming integrity
def test_integrity_check_pages_through_tables_and_still_finds_everything(app, user):
    cl, u = user
    p = app.state.settings.db_path
    for i in range(25):
        credits.reserve(p, u, f"s{i}", 1, "m"); credits.refund(p, u, f"s{i}", "x")
    with db.read(p) as c:
        assert integrity.check(c, page=4) == {}
    if mongo_sql.is_mongo_uri(p):
        d = mongo_sql.database(p)
        d["ledger"].insert_one({"user_id": u, "request_id": "ghost", "kind": "refund", "amount": 3, "status": "refunded", "created_at": 1, "_rowid": 777001})
        d["messages"].insert_one({"id": "mm", "conversation_id": "ghost", "user_id": u, "role": "user", "content": "x", "created_at": 1, "_rowid": 777002})
        with db.read(p) as c:
            rep = integrity.check(c, page=3)
        assert "ghost" in rep["refund_without_matching_reserve"] and rep["orphan:messages.conversation_id->conversations"] == ["ghost"]


# ---------------------------------------------------------------- schema v9
def test_v8_database_migrates_to_v9_preserving_every_ledger_row_and_accepting_new_kinds(tmp_path):
    p = str(tmp_path / "old.db")
    db.migrate(p)
    c = sqlite3.connect(p)
    c.executescript("""
      PRAGMA foreign_keys=OFF;
      ALTER TABLE ledger RENAME TO ledger_new;
      CREATE TABLE ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, request_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('reserve','refund','grant','admin_adjust','period_reset')), amount INTEGER NOT NULL, model TEXT, status TEXT, note TEXT,
        created_at INTEGER NOT NULL, UNIQUE (request_id, kind));
      DROP TABLE ledger_new; PRAGMA user_version=8;
      INSERT INTO users(id,email,password_hash,credits_period_start,created_at) VALUES ('u','u@x.com','h',1,1);
      INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES ('u','g','grant',30,'complete','free',1);
      INSERT INTO ledger(user_id,request_id,kind,amount,model,status,created_at) VALUES ('u','r','reserve',-3,'m','pending',2);
    """)
    c.commit(); c.close()
    c = sqlite3.connect(p)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,created_at) VALUES ('u','x','reversal',-1,1)")
    c.rollback(); c.close()
    db.migrate(p)
    c = sqlite3.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 11
    assert c.execute("SELECT id,request_id,kind,amount,status FROM ledger ORDER BY id").fetchall() == [(1, "g", "grant", 30, "complete"), (2, "r", "reserve", -3, "pending")]
    c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,created_at) VALUES ('u','x','reversal',-1,1)")
    c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,created_at) VALUES ('u','y','period_expire',-1,1)")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,created_at) VALUES ('u','z','bogus',-1,1)")
    assert c.execute("SELECT MAX(id) FROM ledger").fetchone()[0] == 4
    c.close()
