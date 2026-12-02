"""Polar (merchant of record) adapter. STATUS: IMPLEMENTED + TESTED LOCALLY against documented payloads and locally signed events.
NOT VERIFIED against a real Polar sandbox or production account: the field names and the signing-secret handling below come from Polar's public
docs and must be confirmed with a sandbox rehearsal (docs/PAYMENTS.md lists exactly what to check) before any customer pays.

What it does
  verify_and_parse  checks the Standard Webhooks signature (webhook-id / webhook-timestamp / webhook-signature = "v1,<base64 HMAC-SHA256>" over
                    "<id>.<timestamp>.<raw body>") and maps Polar events onto the vendor-independent BillingEvent. Nothing is defaulted: a missing
                    plan, period, payment or subscription id is a 422 so the vendor shows a failure and an operator acts.
  create_checkout   POST {base}/v1/checkouts/ with the Mosaic user id as external_customer_id; returns the hosted checkout URL.
Mapping
  order.paid (billing_reason subscription_create)  -> subscription.activated   payment_id = order id, subscription_id + period_end from the order's subscription
  order.paid (billing_reason subscription_cycle)   -> subscription.renewed
  order.refunded                                   -> payment.refunded         payment_id = the same order id as the grant
  subscription.canceled   (Polar: cancel at period end) -> subscription.cancel_at_period_end
  subscription.revoked    (access ended)           -> subscription.canceled
  subscription.past_due                            -> payment.failed (audit only)
  checkout.* / customer.* / subscription.created|active|updated|uncanceled|cycled / order.created|updated and anything unknown -> acknowledged and ignored
  order.paid with another billing_reason (one-time purchase, plan change) -> 422: Mosaic does not sell those; a human must look.
Not handled: disputes/chargebacks (confirm the event name in the sandbox and map it to payment.chargeback), plan changes with proration, event ordering.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx2 as httpx

from . import billing

SERVERS = {"sandbox": "https://sandbox-api.polar.sh", "production": "https://api.polar.sh"}
SIG_TOLERANCE_NOTE = "Replay window is enforced by the route (WEBHOOK_TOLERANCE_S) on the signed webhook-timestamp."


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _epoch(v: Any) -> int | None:
    if isinstance(v, (int, float)) and v > 0:
        return int(v)
    if isinstance(v, str) and v:
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp())
        except ValueError:
            return None
    return None


def _keys(secret: str) -> list[bytes]:
    """Candidate HMAC keys for one configured secret. Standard Webhooks specifies a base64 key (optionally prefixed `whsec_`); Polar's SDK
    instead uses the raw secret string. Both derive from the same secret, so accepting either is no weaker. The sandbox rehearsal tells which is real."""
    s = secret.strip()
    out: list[bytes] = []
    body = s[6:] if s.startswith("whsec_") else s
    try:
        out.append(base64.b64decode(body, validate=True))
    except (binascii.Error, ValueError):
        pass
    out.append(s.encode())
    return list(dict.fromkeys(k for k in out if k))


class PolarProvider:
    name = "polar"

    # configuration is read at call time so tests and operators can change the environment without a restart hook
    @staticmethod
    def _token() -> str:
        return os.environ.get("POLAR_ACCESS_TOKEN", "")

    @staticmethod
    def _base() -> str:
        return SERVERS["production" if os.environ.get("POLAR_SERVER", "sandbox") == "production" else "sandbox"]

    @staticmethod
    def product_map() -> dict[str, str]:
        """plan -> Polar product id, from POLAR_PRODUCT_MAP='{"pro":"<uuid>","ultimate":"<uuid>"}'."""
        try:
            m = json.loads(os.environ.get("POLAR_PRODUCT_MAP", "") or "{}")
        except ValueError:
            return {}
        return {str(k): str(v) for k, v in m.items()} if isinstance(m, dict) else {}

    def checkout_ready(self) -> bool:
        return bool(self._token()) and bool(self.product_map())

    # ---- inbound ----
    def verify_and_parse(self, raw: bytes, headers: Mapping[str, str], secret: str) -> billing.BillingEvent:
        wid, wts, wsig = headers.get("webhook-id", ""), headers.get("webhook-timestamp", ""), headers.get("webhook-signature", "")
        if not (secret and wid and wts and wsig):
            raise billing.BillingError(401, "bad_signature", "Invalid signature.")
        signed = f"{wid}.{wts}.".encode() + raw
        offered = [p.split(",", 1)[1] for p in wsig.split() if p.startswith("v1,")]
        good = False
        for k in _keys(secret):
            want = base64.b64encode(hmac.new(k, signed, hashlib.sha256).digest()).decode()
            good = any(hmac.compare_digest(want, o) for o in offered) or good  # no early exit: constant work per key
        if not good:
            raise billing.BillingError(401, "bad_signature", "Invalid signature.")
        try:
            ts = int(wts)
            doc = json.loads(raw)
            typ, data = doc["type"], doc["data"]
            assert isinstance(typ, str) and isinstance(data, dict)
        except Exception:
            raise billing.BillingError(422, "invalid_request", "Invalid payload.")
        return self._map(wid, ts, typ, data)

    def _map(self, wid: str, ts: int, typ: str, d: dict) -> billing.BillingEvent:
        def uid() -> str:
            cust = _d(d.get("customer"))
            sub = _d(d.get("subscription"))
            meta = _d(d.get("metadata"))
            smeta = _d(sub.get("metadata"))
            u = cust.get("external_id") or meta.get("user_id") or smeta.get("user_id")
            if not u:
                raise billing.BillingError(422, "missing_user", "The event carries no Mosaic user id (external_customer_id).")
            return str(u)

        def plan_of(product_id: Any) -> str:
            rev = {v: k for k, v in self.product_map().items()}
            if str(product_id) not in rev:
                raise billing.BillingError(422, "unknown_plan", "The paid product is not mapped to a Mosaic plan (POLAR_PRODUCT_MAP).")
            return rev[str(product_id)]

        if typ == "order.paid":
            reason = d.get("billing_reason")
            kind: Any = {"subscription_create": "subscription.activated", "subscription_cycle": "subscription.renewed"}.get(str(reason))
            if kind is None:
                raise billing.BillingError(422, "unsupported_billing_reason", f"order.paid with billing_reason={reason!r} is not something Mosaic sells.")
            sub = _d(d.get("subscription"))
            sub_id = d.get("subscription_id") or sub.get("id")
            period_end = _epoch(sub.get("current_period_end"))
            if not (sub_id and period_end and d.get("id")):
                raise billing.BillingError(422, "invalid_request", "order.paid without order id, subscription id or period end.")
            product = _d(d.get("product"))
            return billing.BillingEvent(event_id=wid, type=kind, user_id=uid(), plan=plan_of(d.get("product_id") or product.get("id")),
                                        period_end=period_end, timestamp=ts, payment_id=str(d["id"]), subscription_id=str(sub_id))
        if typ == "order.refunded":
            if not d.get("id"):
                raise billing.BillingError(422, "invalid_request", "order.refunded without order id.")
            return billing.BillingEvent(event_id=wid, type="payment.refunded", user_id=uid(), timestamp=ts, payment_id=str(d["id"]), reason="refund")
        if typ == "subscription.canceled":
            pe = _epoch(d.get("current_period_end"))
            if not (d.get("id") and pe):
                raise billing.BillingError(422, "invalid_request", "subscription.canceled without id or period end.")
            return billing.BillingEvent(event_id=wid, type="subscription.cancel_at_period_end", user_id=uid(), timestamp=ts, subscription_id=str(d["id"]), period_end=pe)
        if typ == "subscription.revoked":
            if not d.get("id"):
                raise billing.BillingError(422, "invalid_request", "subscription.revoked without id.")
            return billing.BillingEvent(event_id=wid, type="subscription.canceled", user_id=uid(), timestamp=ts, subscription_id=str(d["id"]))
        if typ == "subscription.past_due":
            return billing.BillingEvent(event_id=wid, type="payment.failed", user_id=uid(), timestamp=ts, reason="past_due")
        raise billing.IgnoredEvent(typ)

    # ---- outbound ----
    def create_checkout(self, *, user_id: str, plan: str, success_url: str, cancel_url: str, currency: str = "USD") -> str:
        pid = self.product_map().get(plan)
        if not (self._token() and pid):
            raise billing.BillingError(501, "payments_not_enabled", "Online payment is not enabled. Paid plans are currently activated by an administrator.")
        body = {"products": [pid], "external_customer_id": user_id, "success_url": success_url, "metadata": {"user_id": user_id, "plan": plan}}
        try:
            r = httpx.post(self._base() + "/v1/checkouts/", json=body, headers={"Authorization": f"Bearer {self._token()}"}, timeout=15.0)
        except httpx.HTTPError:
            raise billing.BillingError(502, "payment_provider_unreachable", "The payment provider could not be reached. Try again shortly.")
        if r.status_code not in (200, 201):
            raise billing.BillingError(502, "payment_provider_error", "The payment provider refused to start a checkout.")
        try:
            return str(r.json()["url"])
        except Exception:
            raise billing.BillingError(502, "bad_checkout_url", "The payment provider returned an unusable checkout link.")


billing.register_provider(PolarProvider())
