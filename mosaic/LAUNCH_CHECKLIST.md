> Status labels and the current blocker list live in `PHASE_STATUS.md` (updated 2026-12-03). The owner's to-do list is in the final handover message of that date.

# Launch checklist

## Honest status (2026-12-03)
**Decision: NO-GO.** The product works end to end against faked provider responses (counts in PHASE_STATUS.md and docs/test_output/SUMMARY.md; 6 browser suites; all providers, SMTP, S3, payments and MongoDB mocked or local). It has never talked to a real provider, taken a payment, sent a real email, or run on a host. Cost accounting, retries, verification-by-default, archive/search/export and the cost ledger are built and tested; margin figures rest on assumed usage. Blockers, env vars and spend-limit advice: docs/REMAINING_BLOCKERS.md. Phase view: PHASE_STATUS.md.

## NOT verified (do these before real users)
Priority order:
1. **Live provider test per provider.** Set key + model ID, send a chat, a compare and a synthesis; confirm streaming, usage counts, and error mapping (bad key, rate limit). The adapters follow the documented wire formats but have never hit the real APIs. Check model IDs and request fields against current docs.
2. **Unit economics (partly done: catalogue prices verified 2026-12-02, simulation in docs/MARGIN_SIMULATION.md; remaining: replace assumed usage with telemetry).** Original note: fill in real per-token prices for the chosen models and set `credits` and `monthly_credits` in `config/catalog.json` so that worst case cost (max output tokens) per credit is below revenue per credit with margin. This was **not** calculated: no live pricing was available and inventing numbers would be misleading. Rule of thumb: Pro at $9 must cover payment fees plus the cost of all 600 credits if fully used.
3. **Payment path** (below). Until it exists, paid plans are admin-granted only and the UI says so.
4. **Email:** configure SMTP and test password reset end to end. Email verification is built (default-on, mock mailer only).
5. **Deploy** to a real host per DEPLOYMENT.md; run the smoke test over HTTPS; confirm streaming is not buffered by the proxy.
6. **Legal:** have a lawyer finish the privacy policy and terms (drafts contain placeholders).
7. **Abuse controls:** add email verification and/or captcha; set conservative free credits.
8. Backups tested by restoring once.
9. Replace the landing-page illustration with real screenshots once live.
10. **Database is MongoDB (decided 2026-12-02). Status: TESTED AGAINST MOCK only; VERIFIED AGAINST REAL MONGODB: no (BLOCKED).** Gate: provision a replica set, run `MONGODB_TEST_URI=... pytest tests/test_mongo_real.py tests/test_mongo_backend.py tests/test_mongo_audit.py tests/test_mongo_migration.py tests/test_mongo_hardening.py` and get 0 failures and 0 skipped, rehearse the migration + rollback on staging (docs/MONGODB_MIGRATION.md), then run the load test against it. Do not launch before this.

## Payment gateway readiness (research, verify before relying)
- **Stripe:** most sources found say Pakistan-registered businesses cannot open a Stripe account directly; Stripe's Atlas (US company) is the usual route and is paid with no approval guarantee. One site claimed Pakistan is supported, which contradicts the others. Check stripe.com/global yourself.
- **Merchant of record (Paddle, Lemon Squeezy, Dodo Payments, FastSpring, others):** they handle tax and compliance and pay you out. Lemon Squeezy's supported-countries page reportedly lists Pakistan for bank payouts; Paddle and others have Pakistan pages. Payout eligibility and approval for an AI reseller business must be confirmed with each vendor. Fees quoted by sources are around 5% + $0.50.
- **Local gateways:** Safepay and PayFast serve Pakistani customers and local rails (cards, wallets, Raast); useful for PKR customers, less so for global card subscriptions.
- **Fastest likely path:** apply to one merchant of record now (approval takes time), write the adapter that turns its webhook into the signed payload described in `app/main.py` (`billing_webhook`), and keep admin-granted plans for the first customers. Do not collect cards yourself.
- Some providers restrict reselling model access or require disclosure; read each provider's terms on resale and multi-user apps.

## Prioritized next-day list
1. Add API keys and model IDs locally; run the live provider test (item 1).
2. Do the unit economics (item 2) and edit `config/catalog.json`.
3. Apply to a merchant of record; meanwhile grant early users plans from the admin screen.
4. Configure SMTP; build email verification.
5. Deploy; smoke test; soft-launch to a handful of known users, not the public.
6. Lawyer review of legal pages.


## Phase 2 status (see docs/PHASE2_REPORT.md)
- [ ] Live provider tests run with real keys (`LIVE_TESTS=1 python -m pytest tests/live -q -s`) and pass
- [ ] Admin finance report ("API cost per credit charged") compared with `tools/margin_sim.py` assumptions; credits adjusted
- [ ] Payment provider approved in writing; vendor adapter written against its sandbox
- [ ] SMTP configured; verification and reset emails received end to end
- [ ] Staging deployed, `deploy/smoke.sh` passes, SSE streaming works through the proxy
- [ ] Lawyer review of Terms/Privacy/refund policy
- [ ] MongoDB backups/snapshots scheduled and a restore rehearsed
- [ ] Real-MongoDB suite (`tests/test_mongo_real.py`) executed on a replica set: 0 failed, 0 skipped (currently BLOCKED)
- [ ] SQLite to MongoDB migration rehearsed on staging: dry-run, migrate, verify-only, a deliberate crash + resume, rollback
- [ ] Load test re-run against MongoDB (it has only run on SQLite)
- [ ] Orphan sweep and stale-reserve reaper run in-process (`ORPHAN_SWEEP_INTERVAL_S`, `REAPER_INTERVAL_S`); confirm on staging via `/api/admin/ops` that both report runs, and alert on `sweep_aborted` / repeated failures (no alerting is wired)
- [ ] `--rollback-plan` rehearsed on staging after deliberate post-cutover writes (must refuse without `--force-discard-new-data`)
- [ ] Run `integrity.reconcile_balances` on staging data and on a copy of production before cutover; any row is a finding (users.credits must equal SUM(ledger.amount)). Not yet scheduled or alerting
- [ ] SQLite sources at schema v8: migrate a COPY to v9 first (`tools/sqlite_to_mongo.py` refuses other versions)
- [ ] Payment vendor adapter: register a `BillingProvider`, map its refund/chargeback/failed-payment events onto `app/billing.py` events, test in the vendor sandbox; until then checkout returns 501 and plans are admin-granted
- [ ] Legal review of **financial-record retention**: account deletion removes the user's ledger and usage rows, but `audit_log` keeps pseudonymous user ids. Counsel decides what must be kept for tax/accounting
- [ ] Confirm real `outcome_unknown` (503) behaviour with a fault-injected real replica set; the mock cannot produce it
- [ ] Production boots only with `ADMIN_REQUIRE_MFA=true` and a valid `MFA_ENCRYPTION_KEY` (start-up refuses otherwise). On staging: enrol every admin in MFA before first use and store the key in the secret manager; losing it locks enrolled admins out
- [ ] Reconciliation (`RECONCILE_INTERVAL_S`, default 900): on staging confirm `reconcile_last_complete_sweep_timestamp` advances and `reconcile_open_mismatches` is 0; wire `app/alerts.py` to a real monitoring service (none is connected) and alert when `reconcile_open_mismatches > 0` or the last-complete timestamp is older than 3 intervals
- [ ] Deferred object deletion (`STORAGE_CLEANUP_INTERVAL_S`, default 300): on staging delete a test account and confirm `storage_tombstones_pending` returns to 0 and the objects are gone from the real bucket; alert on `storage_cleanup_stalled`
- [ ] Payment vendor adapter must map the vendor's stable payment/transaction id, subscription id and billing-period end onto `BillingEvent` (see docs/PAYMENTS.md); rehearse duplicate, out-of-order, refund and chargeback events in the vendor sandbox
- [ ] Schema is v10 (`storage_tombstones`): a v8/v9 SQLite source must be migrated on a copy before `tools/sqlite_to_mongo.py`
