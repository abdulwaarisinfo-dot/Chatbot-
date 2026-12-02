# Payment provider eligibility for a Pakistan-based seller (researched 2026-11-16)

## Status (2026-12-03)
- **IMPLEMENTED + TESTED LOCALLY:** a Polar adapter (`app/payments_polar.py`): Standard Webhooks signature check, mapping of order/subscription events to the billing contract, hosted checkout creation, checkout button and return banners in the UI (Playwright, with a stand-in vendor), per-provider webhook route `/api/billing/webhook/polar`, per-currency routing (`BILLING_PROVIDER_USD`, `BILLING_PROVIDER_PKR`; PKR never falls back to the USD vendor).
- **NOT VERIFIED AGAINST POLAR:** every Polar field name, the signature-secret encoding (their docs describe two schemes depending on when the secret was created; the adapter accepts both) and the event names come from public docs read second-hand. Nothing has run against a Polar sandbox. **BLOCKED:** needs your Polar account (apply first) plus the sandbox rehearsal below.
- **NOT HANDLED:** disputes/chargebacks (the contract has no event for them), plan changes/proration (upgrade from Pro to Ultimate mid-period), out-of-order delivery. Until these exist, handle disputes by hand from the vendor dashboard and do not offer in-place plan changes.
- **PKR:** no adapter. Safepay is the candidate; its webhook and checkout docs have not been read. Catalog has no PKR price; setting one is a business decision.
- **Polar eligibility is unconfirmed.** Polar is a merchant of record; whether it accepts a Pakistan-based seller and reselling AI credits must be confirmed in writing before you rely on it. Stripe is not available to Pakistan-registered businesses.

### Sandbox rehearsal checklist (do before any real money)
1. Create the sandbox org, two products (Pro $9/month, Ultimate $19/month), an access token (`checkouts:write`), a webhook endpoint `https://<host>/api/billing/webhook/polar` and note its secret (`BILLING_WEBHOOK_SECRET_POLAR`). Set `POLAR_SERVER=sandbox`, `POLAR_PRODUCT_MAP`.
2. Buy Pro with a test card. Expect: plan becomes Pro, 600 credits granted once, audit row, no alert.
3. Replay the same delivery from the dashboard: expect `duplicate`, no second grant.
4. Trigger a renewal, a cancellation (plan stays until period end), a refund (credits reversed), and a failed payment.
5. Deliver events out of order (cancel before renew). Record what happens; fix before launch if a stale event can downgrade a paying customer.
6. Confirm the real payload size and that `customer.external_id` carries the Mosaic user id.
7. Only then switch `POLAR_SERVER=production` with real products.

**Original research notes follow (2026-11-16).**

The billing webhook in `app/main.py` is a provider-independent contract (HMAC, timestamp tolerance, event-id dedupe); a
real gateway needs an adapter that verifies *that vendor's* signature scheme and maps its events. That adapter must not be
written from memory: it needs the vendor's webhook docs plus a sandbox account.

## Adapter contract (what a real vendor adapter must map; `app/billing.py` is the authority)
An adapter verifies THAT vendor's signature and converts its payload to `BillingEvent`. It must supply, from the vendor's own data and never by default:
- `event_id` (the vendor's delivery/event id), `timestamp` (the vendor's event time; bounded by `WEBHOOK_TOLERANCE_S`), `user_id` (Mosaic's id, carried through checkout metadata);
- `payment_id`: the vendor's stable id of the money movement (transaction / invoice / charge). One credit grant is made per `payment_id`, whatever event ids it arrives under; a refund or chargeback references the same id;
- `subscription_id` and `period_end` (end of the paid billing period, a future time at most 400 days away). One grant is made per (subscription, period): a SECOND payment for a period already granted receives no credits and raises `billing_duplicate_period_payment` (refund it at the vendor);
- `plan`: a paid plan present in `config/catalog.json`. An unknown or free plan, a missing field, or an impossible period is rejected with 422 and not marked processed, so the vendor shows a failure and an operator acts.
Re-delivery of one `payment_id` with a different user, plan, subscription or period is a conflict: nothing is applied, it is audited and `billing_conflicting_event` is raised.
**Not guarded:** ordering between different events (for example a stale cancellation delivered after a renewal). The adapter must map the vendor's own state/timestamps, and the sandbox rehearsal must include out-of-order delivery.
Checkout returns 501 until a ready adapter is configured.

| Option | What the official pages say | Open risk |
|---|---|---|
| Paddle (merchant of record) | Seller-country list excludes only sanctioned countries; Pakistan is not on it. Pays out worldwide. | AUP adds extra checks for generative-AI products and may ask for more information; approval is discretionary. Resellers of AI credits are a category to confirm explicitly. Usage-based billing is in beta. |
| Lemon Squeezy (merchant of record) | Pakistan is listed under bank payouts. | Fees reported third-party as 5% + $0.50; confirm. AI-reseller policy not confirmed. Payout fees apply. |
| Dodo Payments | Own blog says it does not currently onboard Pakistan-based merchants. | Treat as ineligible unless they confirm otherwise in writing. |
| Stripe | Most sources: Pakistan-registered businesses unsupported (Atlas incorporation is the paid workaround). | Not evaluated further. |

**Recommended path:** apply to Paddle and Lemon Squeezy in parallel with the real product URL, pricing, terms and refund policy
live; ask each in writing whether reselling AI model usage (credits) is acceptable and whether payouts to a Pakistani bank account
work. Do not launch paid plans until one confirms. Until a vendor is configured `payments_enabled` stays false, the Billing page says so, and plans cannot be bought online.
Taxes: a merchant of record collects and remits sales tax/VAT; income tax on the payouts in Pakistan is a question for an accountant.
