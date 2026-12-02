"""Payment-provider abstraction. Nothing here talks to a payment vendor and no vendor is selected or approved.

A concrete gateway adapter (Paddle, Lemon Squeezy, ...) implements BillingProvider: it verifies THAT vendor's own signature scheme, maps the vendor's
payload onto BillingEvent, and optionally creates checkout sessions. Everything after that (idempotency, credit allocation, reversals, audit) is
vendor-independent and lives in apply_event(), which is tested without any vendor. The only provider shipped is SignedJsonProvider: Mosaic's own
HMAC-signed contract, used by tests, by a thin gateway-translation service, or by `curl` in staging. It is not a vendor integration.

STABLE IDENTIFIERS. A vendor may deliver the same payment under several event ids (retries, a second webhook endpoint, "created" then "paid"), so the event id
is only the first line of defence. Money is keyed by what the vendor calls the payment/transaction/invoice (`payment_id`), and a billing period by
(`subscription_id`, `period_end`). An adapter MUST map these from the vendor's payload; an activation or renewal without them is rejected, never defaulted.
  - one grant per payment_id         (ledger request_id `grant:<payment_id>`, UNIQUE with kind)
  - one grant per subscription period (marker `period:<subscription_id>:<period_end>`); a SECOND payment for a period already granted is not granted, is audited
    and alerted (the customer was probably charged twice at the vendor: a human must refund it there)
  - one reversal per payment_id      (`reversal:<payment_id>`) whatever mix of refund and chargeback events arrives
  - the same payment_id re-delivered with a different user, plan, subscription or period is a CONFLICT: nothing is applied, it is audited and alerted.

Event semantics (all idempotent; every one writes an audit_log row in the SAME transaction as its effect; alerts are returned and sent after commit):
  subscription.activated | subscription.renewed   REQUIRES plan (a paid plan in the catalog), period_end (future, at most 400 days away), payment_id, subscription_id.
                                                  plan := plan; plan_expires_at := the later of period_end and a same-plan payment-sourced expiry; grants the plan's
                                                  monthly credits once per payment (ledger kind 'grant')
  subscription.cancel_at_period_end               REQUIRES subscription_id, period_end. Payment-sourced plans only; never extends access. Access continues until
                                                  period_end, then the normal lapse downgrades the plan
  subscription.canceled                           REQUIRES subscription_id. Payment-sourced plans only (an admin-granted plan is left alone): plan := free
                                                  (credits already granted stay: they were paid for)
  payment.failed                                  audit only. The vendor retries/dunns; entitlement ends when plan_expires_at passes without a renewal
  payment.refunded | payment.chargeback           REQUIRES payment_id. Claws back the credits granted by that payment (clamped at the current balance; the shortfall is
                                                  recorded, never invented as a negative balance). Downgrades a payment-sourced plan only if that payment is what
                                                  currently provides the entitlement (a later renewal that is still paid for keeps the plan)
Ordering between different events is the vendor's: an adapter must not deliver a stale cancellation after a newer renewal (not guarded here: see docs/PAYMENTS.md).
"""
from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any, Literal, Optional, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import db

ID_PATTERN = r"^[A-Za-z0-9_.\-]{4,100}$"  # no ':' so the marker keys below can never collide with a vendor id
MAX_PERIOD_S = 400 * 86400


class IgnoredEvent(Exception):
    """A correctly signed vendor event Mosaic has no use for (e.g. checkout.created). Acknowledged with 200 so the vendor does not retry or disable the endpoint."""
    def __init__(self, reason: str):
        self.reason = reason


class BillingError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


_NEEDS = {
    "subscription.activated": ("plan", "period_end", "payment_id", "subscription_id"),
    "subscription.renewed": ("plan", "period_end", "payment_id", "subscription_id"),
    "subscription.cancel_at_period_end": ("period_end", "subscription_id"),
    "subscription.canceled": ("subscription_id",),
    "payment.refunded": ("payment_id",),
    "payment.chargeback": ("payment_id",),
    "payment.failed": (),
}


class BillingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")  # an unknown field is a contract mismatch, not something to ignore
    event_id: str = Field(pattern=ID_PATTERN)
    type: Literal["subscription.activated", "subscription.renewed", "subscription.canceled", "subscription.cancel_at_period_end",
                  "payment.failed", "payment.refunded", "payment.chargeback"]
    user_id: str = Field(min_length=1, max_length=64)
    plan: Optional[str] = Field(default=None, pattern=r"^[a-z0-9_\-]{1,32}$")
    period_end: Optional[int] = Field(default=None, ge=1, le=10**11)
    timestamp: int
    payment_id: Optional[str] = Field(default=None, pattern=ID_PATTERN)
    subscription_id: Optional[str] = Field(default=None, pattern=ID_PATTERN)
    reason: Optional[str] = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _required_fields(self):
        missing = [f for f in _NEEDS[self.type] if getattr(self, f) is None]
        if missing:
            raise ValueError(f"{self.type} requires {', '.join(missing)}")
        return self


class BillingProvider(Protocol):
    name: str

    def verify_and_parse(self, raw: bytes, headers: Mapping[str, str], secret: str) -> BillingEvent: ...
    def create_checkout(self, *, user_id: str, plan: str, success_url: str, cancel_url: str, currency: str = "USD") -> str: ...


class SignedJsonProvider:
    """Mosaic's own contract: JSON body, `X-Signature` = hex HMAC-SHA256(secret, raw body). No checkout (a vendor adapter supplies it)."""
    name = "signed-json"

    def verify_and_parse(self, raw: bytes, headers: Mapping[str, str], secret: str) -> BillingEvent:
        sig = headers.get("x-signature", "")
        if not secret or not sig or not hmac.compare_digest(hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(), sig):
            raise BillingError(401, "bad_signature", "Invalid signature.")
        try:
            return BillingEvent.model_validate_json(raw)
        except Exception:
            raise BillingError(422, "invalid_request", "Invalid payload.")

    def create_checkout(self, *, user_id: str, plan: str, success_url: str, cancel_url: str, currency: str = "USD") -> str:
        raise BillingError(501, "payments_not_enabled", "Online payment is not enabled. Paid plans are currently activated by an administrator.")


_PROVIDERS: dict[str, BillingProvider] = {"signed-json": SignedJsonProvider()}


def register_provider(p: BillingProvider) -> None:
    """Adapters register themselves here (and are selected with BILLING_PROVIDER=<name>)."""
    _PROVIDERS[p.name] = p


def get_provider(name: str = "") -> BillingProvider:
    return _PROVIDERS.get(name or "signed-json") or _PROVIDERS["signed-json"]


def provider_for(currency: str = "USD") -> BillingProvider:
    """One provider per presentment currency. USD uses BILLING_PROVIDER_USD, else BILLING_PROVIDER. Any other currency (PKR) uses ONLY its own
    BILLING_PROVIDER_<CUR>: it must never fall back to the USD provider, which would charge the wrong currency through the wrong vendor."""
    import os
    cur = currency.upper()
    name = os.environ.get(f"BILLING_PROVIDER_{cur}") or (os.environ.get("BILLING_PROVIDER", "") if cur == "USD" else "")
    return get_provider(name)


def checkout_ready(currency: str = "USD") -> bool:
    p = provider_for(currency)
    return p.name != "signed-json" and bool(getattr(p, "checkout_ready", lambda: False)())


def _audit(c: Any, ev: BillingEvent, detail: str) -> None:
    c.execute("INSERT INTO audit_log(actor_id,action,target,detail,created_at) VALUES (?,?,?,?,?)",
              (None, f"webhook:{ev.type}", ev.user_id, f"{ev.event_id} {detail}"[:500], db.now()))


def _alert(name: str, severity: str, summary: str, fingerprint: str, **detail) -> dict:
    return {"name": name, "severity": severity, "summary": summary, "fingerprint": fingerprint, "detail": detail}


def _note(plan: str, until: int, sub: str, event_id: str) -> str:
    return f"plan={plan} until={until} sub={sub} event={event_id}"


def _parse_note(note: str | None) -> dict:
    return dict(kv.split("=", 1) for kv in (note or "").split() if "=" in kv)


def _result(res: dict, alert: dict | None = None) -> dict:
    if alert:
        res["alert"] = alert
    return res


def apply_event(c: Any, plans: dict, ev: BillingEvent) -> dict:
    """Apply one verified event inside the caller's transaction (db.run_tx). Returns a small result dict (a private "alert" key, if present, is sent after
    commit and removed from the response). Raises BillingError for a event that must NOT be marked processed (the vendor should see a failure and an
    operator must act: unknown plan, impossible period); everything else is a normal, audited outcome."""
    if c.execute("SELECT 1 FROM webhook_events WHERE event_id=?", (ev.event_id,)).fetchone():
        return {"ok": True, "duplicate": True}
    t, now = ev.type, db.now()
    if t in ("subscription.activated", "subscription.renewed"):
        spec = plans.get(ev.plan or "")
        if not spec or ev.plan == "free" or int(spec.get("monthly_credits", 0)) <= 0:
            raise BillingError(422, "unknown_plan", "The plan is not a paid plan in the catalog.")
        if not (now < int(ev.period_end or 0) <= now + MAX_PERIOD_S) or int(ev.period_end or 0) <= ev.timestamp:
            raise BillingError(422, "bad_period", "period_end must be in the future, after the event, and within 400 days.")
    try:
        c.execute("INSERT INTO webhook_events(event_id,received_at) VALUES (?,?)", (ev.event_id, now))
    except db.IntegrityError:  # lost a race to a concurrent delivery of the same event
        return {"ok": True, "duplicate": True}
    user = c.execute("SELECT id, plan, plan_expires_at, plan_source, credits FROM users WHERE id=?", (ev.user_id,)).fetchone()
    if not user:
        _audit(c, ev, "ignored: unknown user (money may have been taken for an account that does not exist: needs a human)")
        return _result({"ok": True, "ignored": "unknown_user"}, _alert("billing_unknown_user", "error", f"{t} for an unknown user", f"billing_unknown_user:{ev.event_id}", event_id=ev.event_id))
    if t in ("subscription.activated", "subscription.renewed"):
        amt = int(plans[ev.plan]["monthly_credits"])
        grant_rid = f"grant:{ev.payment_id}"
        prior = c.execute("SELECT user_id, note FROM ledger WHERE request_id=? AND kind='grant'", (grant_rid,)).fetchone()
        if prior:
            p = _parse_note(prior["note"])
            if prior["user_id"] != ev.user_id or p.get("plan") != ev.plan or p.get("until") != str(ev.period_end) or p.get("sub") != ev.subscription_id:
                _audit(c, ev, f"CONFLICT: payment {ev.payment_id} was already applied with different details; nothing applied")
                return _result({"ok": True, "ignored": "conflicting_payment"}, _alert("billing_conflicting_event", "critical",
                               f"payment {ev.payment_id} re-delivered with different user/plan/period", f"billing_conflict:{ev.payment_id}", payment_id=ev.payment_id, event_id=ev.event_id))
            _audit(c, ev, f"duplicate of payment {ev.payment_id} under another event id; nothing applied")
            return {"ok": True, "duplicate": True, "duplicate_of": "payment"}
        try:
            c.execute("INSERT INTO webhook_events(event_id,received_at) VALUES (?,?)", (f"period:{ev.subscription_id}:{ev.period_end}", now))
        except db.IntegrityError:
            _audit(c, ev, f"second payment {ev.payment_id} for subscription {ev.subscription_id} period ending {ev.period_end}; no credits granted")
            return _result({"ok": True, "ignored": "period_already_granted"}, _alert("billing_duplicate_period_payment", "error",
                           f"a second payment {ev.payment_id} arrived for an already-granted period of subscription {ev.subscription_id}: refund it at the vendor",
                           f"billing_dup_period:{ev.payment_id}", payment_id=ev.payment_id, subscription_id=ev.subscription_id, user_id=ev.user_id))
        keep = int(user["plan_expires_at"] or 0) if (user["plan_source"] == "payment" and user["plan"] == ev.plan) else 0
        try:
            c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
                      (ev.user_id, grant_rid, "grant", amt, "complete", _note(str(ev.plan), int(ev.period_end or 0), str(ev.subscription_id), ev.event_id), now))
        except db.IntegrityError:  # a concurrent delivery of the same payment won
            return {"ok": True, "duplicate": True, "duplicate_of": "payment"}
        c.execute("UPDATE users SET plan=?, plan_expires_at=?, plan_source='payment', credits=credits+?, credits_period_start=? WHERE id=?",
                  (ev.plan, max(keep, int(ev.period_end or 0)), amt, now, ev.user_id))
        _audit(c, ev, f"payment={ev.payment_id} sub={ev.subscription_id} plan={ev.plan} credits=+{amt} until={ev.period_end}")
        return {"ok": True}
    if t in ("subscription.cancel_at_period_end", "subscription.canceled"):
        known = [r["note"] for r in c.execute("SELECT note FROM ledger WHERE user_id=? AND kind='grant' ORDER BY id DESC LIMIT 100", (ev.user_id,)).fetchall()]
        if not any(_parse_note(n).get("sub") == ev.subscription_id for n in known):
            _audit(c, ev, f"ignored: subscription {ev.subscription_id} has no payment recorded for this user")
            return _result({"ok": True, "ignored": "unknown_subscription"}, _alert("billing_unknown_subscription", "warning",
                           f"{t} for a subscription this user never paid for", f"billing_unknown_sub:{ev.event_id}", user_id=ev.user_id, subscription_id=ev.subscription_id))
        if user["plan_source"] != "payment" or user["plan"] == "free":
            _audit(c, ev, "ignored: the current plan is not payment-sourced (admin-granted or free): left unchanged")
            return {"ok": True, "ignored": "not_payment_sourced"}
        if t == "subscription.canceled" or int(ev.period_end or 0) <= now:
            c.execute("UPDATE users SET plan='free', plan_expires_at=NULL, plan_source=NULL WHERE id=?", (ev.user_id,))
            _audit(c, ev, "plan := free")
        else:
            cur = int(user["plan_expires_at"] or 0)
            new_exp = min(cur, int(ev.period_end or 0)) if cur else int(ev.period_end or 0)  # a cancellation can shorten access, never extend it
            c.execute("UPDATE users SET plan_expires_at=? WHERE id=?", (new_exp, ev.user_id))
            _audit(c, ev, f"access until {new_exp}")
        return {"ok": True}
    if t == "payment.failed":
        _audit(c, ev, f"reason={ev.reason or 'unspecified'}; no change (entitlement ends at plan_expires_at without a renewal)")
        return {"ok": True}
    # payment.refunded | payment.chargeback
    orig = c.execute("SELECT user_id, amount, note FROM ledger WHERE request_id=? AND kind='grant'", (f"grant:{ev.payment_id}",)).fetchone()
    if not orig or orig["user_id"] != ev.user_id:
        _audit(c, ev, f"ignored: no matching grant for payment {ev.payment_id}")
        return _result({"ok": True, "ignored": "unknown_payment"}, _alert("billing_unmatched_reversal", "error",
                       f"{t} for payment {ev.payment_id} that has no matching grant for this user", f"billing_unmatched:{ev.payment_id}", payment_id=ev.payment_id, user_id=ev.user_id))
    rid = f"reversal:{ev.payment_id}"  # one reversal per payment, whatever mix of refund/chargeback events arrives
    if c.execute("SELECT 1 FROM ledger WHERE request_id=? AND kind='reversal'", (rid,)).fetchone():
        _audit(c, ev, "ignored: already reversed")
        return {"ok": True, "ignored": "already_reversed"}
    applied = min(int(orig["amount"]), max(0, int(user["credits"])))
    short = int(orig["amount"]) - applied
    c.execute("INSERT INTO ledger(user_id,request_id,kind,amount,status,note,created_at) VALUES (?,?,?,?,?,?,?)",
              (ev.user_id, rid, "reversal", -applied, "complete", f"{t} of payment {ev.payment_id}: clawed back {applied} of {orig['amount']}", now))
    c.execute("UPDATE users SET credits=credits-? WHERE id=?", (applied, ev.user_id))
    until = int(_parse_note(orig["note"]).get("until", "0") or 0)
    cur = user["plan_expires_at"]
    downgraded = user["plan_source"] == "payment" and (cur is None or int(cur) <= until)
    if downgraded:
        c.execute("UPDATE users SET plan='free', plan_expires_at=NULL, plan_source=NULL WHERE id=?", (ev.user_id,))
    _audit(c, ev, f"reversal of payment {ev.payment_id}: -{applied} credits, unrecoverable shortfall {short}, plan {'downgraded' if downgraded else 'kept (a later paid period exists or plan not payment-sourced)'}")
    res = {"ok": True, "reversed": applied, "shortfall": short}
    return _result(res, _alert("billing_reversal_shortfall", "warning", f"reversal of {ev.payment_id} could not claw back {short} credits already spent",
                               f"billing_shortfall:{ev.payment_id}", payment_id=ev.payment_id, user_id=ev.user_id, shortfall=short) if short else None)
