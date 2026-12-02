"""Adversarial billing: duplicate payments under different event ids, conflicting re-deliveries, impossible periods, stale/forged cancellations, out-of-order reversals.
Events are signed with the provider-independent contract (app/billing.py); no payment vendor exists. SQLite and tests/fakemongo.py (MOCK)."""
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, balance, sign
from test_costs_retries import make, ok_openai

from app import alerts, db, integrity, metrics, mongo_sql
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)
NOW = lambda: int(time.time())


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "b.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    metrics.reset()
    alerts.reset([alerts.MemorySink()])
    yield make(env, monkeypatch, lambda r: ok_openai())
    alerts.reset()


@pytest.fixture
def user(app):
    cl = Client(app); cl.__enter__(); cl.signup()
    with db.read(app.state.settings.db_path) as c:
        uid = c.execute("SELECT id FROM users WHERE email='a@example.com'").fetchone()[0]
    yield cl, uid
    cl.__exit__()


def send(cl, **kw):
    body = {"timestamp": NOW(), **kw}
    raw, sig = sign(body, "whsec_test")
    return cl.c.post("/api/billing/webhook", content=raw, headers={"X-Signature": sig, "content-type": "application/json"})


def act(cl, u, ev="evt_a_0001", pay="pay_0001", sub="sub_0001", end=None, plan="pro", typ="subscription.activated", **kw):
    return send(cl, event_id=ev, type=typ, user_id=u, plan=plan, period_end=NOW() + 30 * 86400 if end is None else end, payment_id=pay, subscription_id=sub, **kw)


def q(app, sql, a=()):
    with db.read(app.state.settings.db_path) as c:
        return [tuple(r) for r in c.execute(sql, a)]


def sent():
    return [a.name for a in alerts._sinks[0].sent]


def recon(app):
    with db.read(app.state.settings.db_path) as c:
        return integrity.reconcile_balances(c)


# ------------------------------------------------------------------ validation: no silent defaults
@pytest.mark.parametrize("drop", ["plan", "period_end", "payment_id", "subscription_id"])
def test_activation_and_renewal_require_every_money_field_nothing_is_defaulted(app, user, drop):
    cl, u = user
    body = dict(event_id="evt_x_0001", type="subscription.activated", user_id=u, plan="pro", period_end=NOW() + 86400 * 30, payment_id="pay_x_01", subscription_id="sub_x_01")
    body.pop(drop)
    b = balance(app, "a@example.com")
    assert send(cl, **body).status_code == 422 and balance(app, "a@example.com") == b
    assert q(app, "SELECT COUNT(*) FROM webhook_events")[0][0] == 0


def test_period_end_zero_past_far_future_or_before_the_event_is_rejected_and_nothing_is_granted(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    for i, end in enumerate([0, NOW() - 5, NOW() + 401 * 86400, 10 ** 12]):
        r = act(cl, u, ev=f"evt_p_000{i}", pay=f"pay_p_000{i}", end=end)
        assert r.status_code in (422,), (end, r.text)
    r = act(cl, u, ev="evt_p_0009", pay="pay_p_0009", end=NOW() + 100, timestamp=NOW() + 200)  # future, but before the event's own timestamp
    assert r.status_code == 422 and r.json()["error"]["code"] in ("bad_period", "invalid_request")
    assert balance(app, "a@example.com") == b and q(app, "SELECT plan, plan_expires_at FROM users")[0][0] == "free"
    assert q(app, "SELECT COUNT(*) FROM webhook_events")[0][0] == 0, "not marked processed: the vendor sees the failure"
    assert "billing_event_rejected" in sent()


def test_unknown_free_or_non_paid_plans_are_rejected(app, user):
    cl, u = user
    for plan in ("enterprise", "free", "nonexistent"):
        r = act(cl, u, ev=f"evt_{plan}_01", pay=f"pay_{plan}_01", plan=plan)
        assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_plan", plan
    assert q(app, "SELECT plan FROM users")[0][0] == "free" and "billing_event_rejected" in sent()


def test_unknown_fields_and_malformed_ids_are_rejected(app, user):
    cl, u = user
    assert act(cl, u, original_event_id="evt_old_0001").status_code == 422          # old contract field: not silently ignored
    assert act(cl, u, ev="evt:with:colon").status_code == 422                         # ':' is reserved for internal marker keys
    assert act(cl, u, pay="p").status_code == 422
    assert q(app, "SELECT COUNT(*) FROM ledger WHERE kind='grant'")[0][0] == 1, "only the signup grant exists"


# ------------------------------------------------------------------ one payment, many event ids
def test_the_same_payment_under_different_event_ids_grants_once(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    end = NOW() + 30 * 86400
    assert act(cl, u, ev="evt_one_0001", end=end).json() == {"ok": True}
    r = act(cl, u, ev="evt_two_0002", end=end)
    assert r.json() == {"ok": True, "duplicate": True, "duplicate_of": "payment"}
    assert balance(app, "a@example.com") == b + 600 and q(app, "SELECT COUNT(*) FROM ledger WHERE request_id='grant:pay_0001'")[0][0] == 1
    assert act(cl, u, ev="evt_two_0002", end=end).json()["duplicate"] is True and recon(app) == []


def test_concurrent_deliveries_of_one_payment_under_many_event_ids_grant_once(app, user):
    cl, u = user
    b = balance(app, "a@example.com"); end = NOW() + 30 * 86400
    out = []
    ts = [threading.Thread(target=lambda i=i: out.append(act(cl, u, ev=f"evt_cc_000{i}", end=end).status_code)) for i in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert set(out) == {200} and balance(app, "a@example.com") == b + 600 and recon(app) == []
    assert q(app, "SELECT COUNT(*) FROM ledger WHERE kind='grant' AND request_id LIKE 'grant:%'")[0][0] == 1


def test_a_payment_redelivered_with_different_details_is_a_conflict_nothing_changes_and_it_is_alerted(app, user):
    cl, u = user
    end = NOW() + 30 * 86400
    act(cl, u, end=end)
    before = (balance(app, "a@example.com"), q(app, "SELECT plan, plan_expires_at FROM users")[0])
    for kw in ({"plan": "ultimate"}, {"end": end + 86400}, {"sub": "sub_other_9"}):
        r = act(cl, u, ev=f"evt_cf_{len(kw)}{list(kw)[0][:3]}", **{"end": end, **kw})
        assert r.json().get("ignored") == "conflicting_payment", kw
    assert (balance(app, "a@example.com"), q(app, "SELECT plan, plan_expires_at FROM users")[0]) == before
    assert sent().count("billing_conflicting_event") == 1, "three conflicts, one page (throttled per payment); every one is in the audit log"
    assert sum("CONFLICT" in r[0] for r in q(app, "SELECT detail FROM audit_log WHERE action='webhook:subscription.activated'")) == 3
    assert any("CONFLICT" in r[0] for r in q(app, "SELECT detail FROM audit_log WHERE action='webhook:subscription.activated'"))


def test_the_same_payment_id_for_another_user_is_a_conflict_not_a_second_grant(app, user):
    cl, u = user
    other = Client(app); other.__enter__(); other.signup("b@example.com")
    ub = q(app, "SELECT id FROM users WHERE email='b@example.com'")[0][0]
    end = NOW() + 30 * 86400
    act(cl, u, end=end)
    bb = balance(app, "b@example.com")
    assert act(cl, ub, ev="evt_thief_01", end=end).json()["ignored"] == "conflicting_payment"
    assert balance(app, "b@example.com") == bb and q(app, "SELECT plan FROM users WHERE id=?", (ub,))[0][0] == "free"
    other.__exit__()


# ------------------------------------------------------------------ one period, many payments
def test_a_second_payment_for_an_already_granted_period_gets_no_credits_and_is_alerted_for_refund(app, user):
    cl, u = user
    end = NOW() + 30 * 86400
    act(cl, u, ev="evt_pp_0001", pay="pay_first_1", end=end)
    b = balance(app, "a@example.com")
    r = act(cl, u, ev="evt_pp_0002", pay="pay_second_2", end=end)
    assert r.json()["ignored"] == "period_already_granted" and balance(app, "a@example.com") == b
    assert "billing_duplicate_period_payment" in sent() and recon(app) == []
    # a real next period is fine
    assert act(cl, u, ev="evt_pp_0003", pay="pay_third_3", end=end + 30 * 86400, typ="subscription.renewed").json() == {"ok": True}
    assert balance(app, "a@example.com") == b + 600


def test_renewal_extends_expiry_but_a_late_older_period_never_shortens_it(app, user):
    cl, u = user
    now = NOW()
    act(cl, u, ev="evt_r_00001", pay="pay_r_0001", end=now + 30 * 86400)
    act(cl, u, ev="evt_r_00002", pay="pay_r_0002", end=now + 60 * 86400, typ="subscription.renewed")
    act(cl, u, ev="evt_r_00003", pay="pay_r_0003", end=now + 45 * 86400, typ="subscription.renewed")  # late delivery of an older, distinct, paid period
    assert q(app, "SELECT plan_expires_at FROM users")[0][0] == now + 60 * 86400 and recon(app) == []


# ------------------------------------------------------------------ cancellations
def test_cancellation_for_an_unknown_subscription_is_ignored_and_alerted(app, user):
    cl, u = user
    act(cl, u)
    for typ in ("subscription.canceled", "subscription.cancel_at_period_end"):
        r = send(cl, event_id=f"evt_c_{typ[-4:]}01", type=typ, user_id=u, subscription_id="sub_forged_1", period_end=NOW() + 86400)
        assert r.json()["ignored"] == "unknown_subscription"
    assert q(app, "SELECT plan FROM users")[0][0] == "pro" and "billing_unknown_subscription" in sent()


def test_cancel_at_period_end_never_extends_access_and_cancellation_never_touches_an_admin_comp(app, user):
    cl, u = user
    now = NOW()
    act(cl, u, end=now + 10 * 86400)
    send(cl, event_id="evt_cp_00001", type="subscription.cancel_at_period_end", user_id=u, subscription_id="sub_0001", period_end=now + 90 * 86400)
    assert q(app, "SELECT plan_expires_at FROM users")[0][0] == now + 10 * 86400, "a cancellation cannot lengthen the paid period"
    with db.tx(app.state.settings.db_path) as c:
        c.execute("UPDATE users SET plan_source='admin', plan='ultimate', plan_expires_at=NULL WHERE id=?", (u,))
    r = send(cl, event_id="evt_cp_00002", type="subscription.canceled", user_id=u, subscription_id="sub_0001")
    assert r.json()["ignored"] == "not_payment_sourced" and q(app, "SELECT plan FROM users")[0][0] == "ultimate"


# ------------------------------------------------------------------ reversals
def test_refunding_an_old_payment_keeps_the_plan_while_a_later_period_is_still_paid(app, user):
    cl, u = user
    now = NOW()
    act(cl, u, ev="evt_o_00001", pay="pay_old_01", end=now + 30 * 86400)
    act(cl, u, ev="evt_o_00002", pay="pay_new_02", end=now + 60 * 86400, typ="subscription.renewed")
    r = send(cl, event_id="evt_o_refund", type="payment.refunded", user_id=u, payment_id="pay_old_01")
    assert r.json()["reversed"] == 600 and q(app, "SELECT plan FROM users")[0][0] == "pro", "the renewal that is still paid for keeps access"
    r = send(cl, event_id="evt_o_refun2", type="payment.chargeback", user_id=u, payment_id="pay_new_02")
    assert r.json()["reversed"] == 600 and q(app, "SELECT plan FROM users")[0][0] == "free"
    assert recon(app) == []


def test_a_reversal_with_a_shortfall_raises_a_warning_and_a_reversal_of_an_unknown_payment_an_error(app, user):
    from app import credits
    cl, u = user
    act(cl, u)
    credits.reserve(app.state.settings.db_path, u, "spent-1", 500, "m")
    r = send(cl, event_id="evt_s_00001", type="payment.refunded", user_id=u, payment_id="pay_0001")
    assert r.json()["shortfall"] > 0 and "billing_reversal_shortfall" in sent() and balance(app, "a@example.com") == 0
    assert send(cl, event_id="evt_s_00002", type="payment.refunded", user_id=u, payment_id="pay_nope_1").json()["ignored"] == "unknown_payment"
    assert "billing_unmatched_reversal" in sent()


def test_an_event_for_an_unknown_user_is_audited_and_alerted_not_silently_dropped(app, user):
    cl, u = user
    r = act(cl, "no-such-user")
    assert r.json()["ignored"] == "unknown_user" and "billing_unknown_user" in sent()
    assert q(app, "SELECT COUNT(*) FROM audit_log WHERE action='webhook:subscription.activated' AND target='no-such-user'")[0][0] == 1


def test_the_response_never_leaks_the_internal_alert_payload(app, user):
    cl, u = user
    r = act(cl, "no-such-user")
    assert "alert" not in r.json()


def test_a_random_event_storm_keeps_the_ledger_invariant(app, user):
    import random
    cl, u = user
    rnd = random.Random(7)
    now = NOW()
    for i in range(60):
        kind = rnd.choice(["act", "act", "ren", "dup", "refund", "chargeback", "cancel", "fail"])
        n = rnd.randrange(6)
        ev = f"evt_f_{i:05d}"
        if kind in ("act", "ren", "dup"):
            act(cl, u, ev=ev, pay=f"pay_f_{n}", sub=f"sub_f_{n % 2}", end=now + (30 + 30 * (n % 3)) * 86400, typ="subscription.renewed" if kind == "ren" else "subscription.activated")
        elif kind in ("refund", "chargeback"):
            send(cl, event_id=ev, type=f"payment.{kind if kind == 'chargeback' else 'refunded'}", user_id=u, payment_id=f"pay_f_{n}")
        elif kind == "cancel":
            send(cl, event_id=ev, type="subscription.canceled", user_id=u, subscription_id=f"sub_f_{n % 2}")
        else:
            send(cl, event_id=ev, type="payment.failed", user_id=u)
    assert recon(app) == [] and balance(app, "a@example.com") >= 0
    assert q(app, "SELECT COUNT(*) FROM ledger WHERE kind='reversal'")[0][0] <= q(app, "SELECT COUNT(*) FROM ledger WHERE request_id LIKE 'grant:%'")[0][0]
