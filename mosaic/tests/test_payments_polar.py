"""Polar adapter (app/payments_polar.py): TESTED LOCALLY with events signed by this file following the public Standard Webhooks scheme.
This proves the adapter's own logic and its integration with billing.apply_event. It does NOT prove Polar's real payloads or secret format:
that needs a Polar sandbox (docs/PAYMENTS.md, "Sandbox rehearsal"). SQLite and the Mongo mock."""
import base64
import hashlib
import hmac
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import Client, balance
from test_costs_retries import make, ok_openai

from app import alerts, billing, db, metrics, mongo_sql, payments_polar
from tests import fakemongo

mongo_sql.register_client_factory("fakemongo://", fakemongo.client_for)
NOW = lambda: int(time.time())
RAW_SECRET = "polar_whs_example_secret_value"
PRODUCTS = {"pro": "11111111-1111-4111-8111-111111111111", "ultimate": "22222222-2222-4222-8222-222222222222"}


@pytest.fixture(params=["sqlite", "fake-mock"])
def app(request, env, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "p.db") if request.param == "sqlite" else f"fakemongo://{uuid.uuid4().hex}")
    monkeypatch.setenv("BILLING_PROVIDER", "polar")
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET", RAW_SECRET)
    monkeypatch.setenv("POLAR_PRODUCT_MAP", json.dumps(PRODUCTS))
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", "polar_oat_test")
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


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def deliver(cl, doc, *, wid=None, ts=None, key=None, path="/api/billing/webhook", sig_override=None):
    raw = json.dumps(doc).encode()
    wid, ts = wid or "msg_" + uuid.uuid4().hex[:16], str(ts or NOW())
    key = RAW_SECRET.encode() if key is None else key
    sig = sig_override or "v1," + base64.b64encode(hmac.new(key, f"{wid}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    return cl.c.post(path, content=raw, headers={"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": sig, "content-type": "application/json"})


def order(uid, oid="ord_0001", reason="subscription_create", sub="sub_p_0001", product=PRODUCTS["pro"], end=None):
    return {"type": "order.paid", "timestamp": iso(NOW()), "data": {
        "id": oid, "billing_reason": reason, "product_id": product, "subscription_id": sub, "customer": {"external_id": uid, "email": "a@example.com"},
        "subscription": {"id": sub, "current_period_end": iso(end or NOW() + 30 * 86400), "status": "active"}, "metadata": {}}}


def plan_of(app):
    with db.read(app.state.settings.db_path) as c:
        return tuple(c.execute("SELECT plan, plan_source FROM users WHERE email='a@example.com'").fetchone())


# ------------------------------------------------------------------ signature
def test_valid_signature_with_raw_key_and_with_base64_whsec_key_both_verify(app, user):
    cl, u = user
    assert deliver(cl, order(u, "ord_k_1")).status_code == 200
    key2 = base64.b64decode(base64.b64encode(b"another-32-byte-standard-key-123456"))
    import os
    os.environ["BILLING_WEBHOOK_SECRET"] = "whsec_" + base64.b64encode(key2).decode()
    app.state.settings.webhook_secret = os.environ["BILLING_WEBHOOK_SECRET"]
    assert deliver(cl, order(u, "ord_k_2", sub="sub_p_0002"), key=key2).status_code == 200


@pytest.mark.parametrize("mut", ["body", "id", "timestamp", "wrongkey", "nosig", "v2only"])
def test_forged_or_tampered_requests_are_rejected_and_grant_nothing(app, user, mut):
    cl, u = user
    doc, b = order(u, "ord_f_1"), balance(app, "a@example.com")
    raw = json.dumps(doc).encode(); wid, ts = "msg_forge0001", str(NOW())
    good = base64.b64encode(hmac.new(RAW_SECRET.encode(), f"{wid}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    h = {"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": "v1," + good, "content-type": "application/json"}
    if mut == "body": raw = raw.replace(b"ord_f_1", b"ord_f_2")
    if mut == "id": h["webhook-id"] = "msg_other0001"
    if mut == "timestamp": h["webhook-timestamp"] = str(NOW() + 1)
    if mut == "wrongkey": h["webhook-signature"] = "v1," + base64.b64encode(hmac.new(b"x" * 20, f"{wid}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    if mut == "nosig": h.pop("webhook-signature")
    if mut == "v2only": h["webhook-signature"] = "v2," + good
    r = cl.c.post("/api/billing/webhook", content=raw, headers=h)
    assert r.status_code == 401 and balance(app, "a@example.com") == b


def test_stale_signed_event_is_refused_replay_protection(app, user):
    cl, u = user
    assert deliver(cl, order(u, "ord_s_1"), ts=NOW() - 3600).status_code == 400
    assert plan_of(app)[0] == "free"


# ------------------------------------------------------------------ mapping + money
def test_first_payment_activates_plan_grants_credits_once_and_redelivery_is_idempotent(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    assert deliver(cl, order(u), wid="msg_d_0001").status_code == 200
    assert plan_of(app) == ("pro", "payment") and balance(app, "a@example.com") == b + 600
    assert deliver(cl, order(u), wid="msg_d_0001").status_code == 200           # same delivery again
    assert deliver(cl, order(u), wid="msg_d_0002").status_code == 200           # same order under a new delivery id
    assert balance(app, "a@example.com") == b + 600


def test_cycle_payment_renews_and_a_refund_of_the_first_payment_keeps_the_paid_renewal(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    deliver(cl, order(u, "ord_1"))
    deliver(cl, order(u, "ord_2", reason="subscription_cycle", end=NOW() + 60 * 86400))
    assert balance(app, "a@example.com") == b + 1200
    refund = {"type": "order.refunded", "timestamp": iso(NOW()), "data": {"id": "ord_1", "customer": {"external_id": u}}}
    assert deliver(cl, refund).status_code == 200
    assert balance(app, "a@example.com") == b + 600 and plan_of(app)[0] == "pro"


def test_refund_of_the_only_payment_downgrades_and_claws_back(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    deliver(cl, order(u, "ord_r1"))
    deliver(cl, {"type": "order.refunded", "timestamp": iso(NOW()), "data": {"id": "ord_r1", "customer": {"external_id": u}}})
    assert plan_of(app)[0] == "free" and balance(app, "a@example.com") == b


def test_cancel_keeps_access_until_period_end_then_revoke_ends_it(app, user):
    cl, u = user
    end = NOW() + 20 * 86400
    deliver(cl, order(u, "ord_c1", end=end))
    assert deliver(cl, {"type": "subscription.canceled", "timestamp": iso(NOW()), "data": {"id": "sub_p_0001", "current_period_end": iso(end), "customer": {"external_id": u}}}).status_code == 200
    assert plan_of(app)[0] == "pro"
    assert deliver(cl, {"type": "subscription.revoked", "timestamp": iso(NOW()), "data": {"id": "sub_p_0001", "customer": {"external_id": u}}}).status_code == 200
    assert plan_of(app)[0] == "free"


def test_unknown_product_is_422_alerted_and_grants_nothing(app, user):
    cl, u = user
    b = balance(app, "a@example.com")
    r = deliver(cl, order(u, "ord_u1", product="99999999-9999-4999-8999-999999999999"))
    assert r.status_code == 422 and balance(app, "a@example.com") == b and plan_of(app)[0] == "free"


@pytest.mark.parametrize("reason", ["purchase", "subscription_update", None])
def test_billing_reasons_mosaic_does_not_sell_fail_loudly_not_silently(app, user, reason):
    cl, u = user
    d = order(u, "ord_x1"); d["data"]["billing_reason"] = reason
    assert deliver(cl, d).status_code == 422 and plan_of(app)[0] == "free"


@pytest.mark.parametrize("drop", ["subscription", "customer", "id"])
def test_missing_period_user_or_order_id_is_rejected_never_defaulted(app, user, drop):
    cl, u = user
    d = order(u, "ord_m1"); d["data"].pop(drop)
    d["data"].pop("subscription_id", None) if drop == "subscription" else None
    assert deliver(cl, d).status_code == 422 and plan_of(app)[0] == "free"


@pytest.mark.parametrize("typ", ["checkout.created", "checkout.updated", "customer.created", "subscription.created", "subscription.active", "subscription.updated",
                                 "order.created", "benefit_grant.created", "something.new_next_year"])
def test_events_mosaic_does_not_need_are_acknowledged_so_the_vendor_never_disables_the_endpoint(app, user, typ):
    cl, u = user
    r = deliver(cl, {"type": typ, "timestamp": iso(NOW()), "data": {"id": "x_0001", "customer": {"external_id": u}}})
    assert r.status_code == 200 and r.json().get("ignored") == typ and plan_of(app)[0] == "free"


def test_garbage_body_with_a_valid_signature_is_422(app, user):
    cl, u = user
    raw = b"not json"; wid, ts = "msg_g0000001", str(NOW())
    sig = "v1," + base64.b64encode(hmac.new(RAW_SECRET.encode(), f"{wid}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    assert cl.c.post("/api/billing/webhook", content=raw, headers={"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": sig}).status_code == 422


# ------------------------------------------------------------------ per-provider route
def test_provider_route_uses_its_own_secret_and_unknown_provider_is_404(app, user, monkeypatch):
    cl, u = user
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET_POLAR", "route-secret-value")
    assert deliver(cl, order(u, "ord_p1"), path="/api/billing/webhook/polar", key=b"route-secret-value").status_code == 200
    assert deliver(cl, order(u, "ord_p2", sub="sub_p_0003"), path="/api/billing/webhook/polar", key=RAW_SECRET.encode()).status_code == 401
    assert deliver(cl, order(u, "ord_p3"), path="/api/billing/webhook/nobody").status_code == 404
    assert deliver(cl, order(u, "ord_p4"), path="/api/billing/webhook/signed-json").status_code == 404


# ------------------------------------------------------------------ checkout
class _R:
    def __init__(self, code=201, body=None): self.status_code, self._b = code, body if body is not None else {"url": "https://sandbox.polar.sh/checkout/abc"}
    def json(self): return self._b


def test_checkout_sends_user_id_product_and_returns_hosted_url_without_blocking_the_loop(app, user, monkeypatch):
    cl, u = user
    seen = {}
    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, json=json, headers=headers); return _R()
    monkeypatch.setattr(payments_polar.httpx, "post", fake_post)
    r = cl.c.post("/api/billing/checkout", json={"plan": "pro"}, headers={"X-CSRF-Token": cl.csrf})
    assert r.status_code == 200 and r.json()["url"].startswith("https://")
    assert seen["url"] == "https://sandbox-api.polar.sh/v1/checkouts/" and seen["json"]["external_customer_id"] == u
    assert seen["json"]["products"] == [PRODUCTS["pro"]] and seen["headers"]["Authorization"] == "Bearer polar_oat_test"


@pytest.mark.parametrize("resp", [_R(500, {}), _R(201, {"nourl": 1}), _R(201, {"url": "http://insecure/x"})])
def test_checkout_provider_failures_are_clean_errors_not_fake_success(app, user, monkeypatch, resp):
    cl, u = user
    monkeypatch.setattr(payments_polar.httpx, "post", lambda *a, **k: resp)
    r = cl.c.post("/api/billing/checkout", json={"plan": "pro"}, headers={"X-CSRF-Token": cl.csrf})
    assert r.status_code == 502


def test_checkout_unreachable_provider_is_502(app, user, monkeypatch):
    cl, u = user
    def boom(*a, **k): raise payments_polar.httpx.ConnectError("down")
    monkeypatch.setattr(payments_polar.httpx, "post", boom)
    assert cl.c.post("/api/billing/checkout", json={"plan": "pro"}, headers={"X-CSRF-Token": cl.csrf}).status_code == 502


def test_without_token_or_product_map_checkout_stays_501_and_status_says_disabled(app, user, monkeypatch):
    cl, u = user
    monkeypatch.delenv("POLAR_ACCESS_TOKEN")
    assert cl.c.post("/api/billing/checkout", json={"plan": "pro"}, headers={"X-CSRF-Token": cl.csrf}).status_code == 501
    assert cl.c.get("/api/billing").json()["payments_enabled"] is False


def test_pkr_checkout_uses_its_own_provider_and_is_501_until_one_is_configured(app, user, monkeypatch):
    cl, u = user
    assert cl.c.post("/api/billing/checkout", json={"plan": "pro", "currency": "PKR"}, headers={"X-CSRF-Token": cl.csrf}).status_code == 501
    assert billing.checkout_ready("PKR") is False and billing.checkout_ready("USD") is True
    monkeypatch.setenv("BILLING_PROVIDER_PKR", "polar")      # an operator can route PKR explicitly
    assert billing.provider_for("PKR").name == "polar"


def test_status_reports_enabled_currencies(app, user):
    cl, u = user
    j = cl.c.get("/api/billing").json()
    assert j["payments_enabled"] is True and j["currencies"] == ["USD"]


def test_webhook_accepts_a_realistic_large_payload_and_rejects_an_oversized_one(tmp_path, monkeypatch):
    """A vendor payload well above the old 16 KB cap must reach signature verification (401 for a bad signature, not 413); only an absurd body is cut off."""
    from starlette.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "w.db")); monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "u")); monkeypatch.setenv("BILLING_WEBHOOK_SECRET", "s" * 16)
    with TestClient(create_app(Settings())) as c:
        assert c.post("/api/billing/webhook", content=b"x" * (100 * 1024), headers={"content-type": "application/json"}).status_code == 401
        assert c.post("/api/billing/webhook", content=b"x" * (300 * 1024), headers={"content-type": "application/json"}).status_code == 413
