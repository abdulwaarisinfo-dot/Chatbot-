# Financial policy, provider and security review (round 3)

Labels: IMPLEMENTED, TESTED LOCALLY, TESTED AGAINST MOCK, BLOCKED. Nothing here is VERIFIED LIVE or VERIFIED AGAINST REAL MONGODB.

## Credit and ledger policy
- Reserve then settle, append-only ledger, `UNIQUE(request_id, kind)`. A repeat of reserve, refund, settle or a webhook is a no-op. TESTED LOCALLY + MOCK.
- Settlement is capped at the reserve (`settle_to`). If the provider's real cost exceeds the reserve, the user is **not** charged more. The platform absorbs it and the shortfall is recorded as `uncovered_micros`. This is a policy: it prevents unauthorised overcharging and accepts bounded under-recovery. The reserve estimate is a heuristic. Watch `uncovered_micros` in the admin finance report; if it is material, raise the reserve estimate, not the cap.
- Balances never go negative: debits require sufficient balance; claw-backs (admin negative adjustment, refund, chargeback) clamp at the balance and record what was applied, with the shortfall in the audit row.
- Invariant `users.credits == SUM(ledger.amount)` is maintained by grants (clamp recorded), `period_expire` and `period_reset` rows, and checked by `integrity.reconcile_balances`.
- Refund and chargeback for the same payment reverse once. A reversal for an unknown or another user's original event is ignored and audited. An admin-comped plan is not downgraded by a payment reversal; its credits still are clawed back.
- Every webhook event commits its dedupe row, grant/plan change and audit row in one transaction. If anything fails, nothing is marked processed, so the provider's retry applies it.
- **Open:** subscription proration on upgrade/downgrade, and chargeback of credits already spent (the shortfall is recorded, not recovered) are policy decisions awaiting the real vendor's event model. Reconciliation against the vendor's records cannot exist until a vendor does.

## Provider adapters (OpenAI, DeepSeek, Anthropic, Gemini): TESTED LOCALLY with mocked HTTP; live BLOCKED
- Timeouts and transport errors map to `ProviderError`; stream closed in `finally` (client disconnect cancels cleanly).
- 429 and 5xx are retryable only before any output; 400/422 `refused`, 401/402/403/404 never retried and shown to users as generic unavailability.
- Usage is normalised (input includes cached; output includes reasoning). The OpenAI `cache_write_tokens` field name is **unconfirmed against a live response**.
- Prices come only from `config/catalog.json`; none are invented here. Whether a model with a missing price is hidden or rejected was **not re-checked this round**.

## Security review (code-level; not a penetration test)
- Unchanged and tested: CSRF origin check, session cookies (HttpOnly, SameSite=Lax, Secure in production), rate limits, upload validation, markdown XSS fuzz (30,025 inputs, 0 violations), admin MFA.
- Document parsers run with limits; subprocess isolation is process-level only, not a sandbox. Hostile-file risk is reduced, not eliminated.
- Anthropic prompt caching retains prompt prefixes at the provider; the privacy text says so. **Not legally reviewed.**
- Not done: dependency vulnerability scan (no network), external penetration test, SSRF review of any future vendor checkout URL beyond the https-only check.

## Round 4 additions (2026-12-03)
Labels as in PHASE_STATUS.md. Nothing here is VERIFIED LIVE or VERIFIED AGAINST REAL MONGODB.

### Billing identifiers and validation (TESTED LOCALLY on SQLite, TESTED AGAINST MOCK on fake MongoDB; no vendor)
- Money is keyed by the vendor's `payment_id` (one grant per payment, ledger `request_id` `grant:<payment_id>`), a billing period by (`subscription_id`, `period_end`) and a reversal by `payment_id`. Event ids only deduplicate redelivery. See docs/PAYMENTS.md for the adapter contract.
- Nothing is defaulted: activation/renewal without plan, period_end, payment_id or subscription_id is a 422; a free/unknown plan or a period that is not in the future, not after the event, or more than 400 days away is a 422 that is NOT marked processed. Unknown JSON fields are rejected.
- Adversarial cases covered by `tests/test_billing_adversarial.py` (both backends): same payment under many event ids (sequential and concurrent), conflicting re-delivery (plan, period, subscription, other user), second payment for one period, out-of-order older period, cancellations for unknown subscriptions or admin-granted plans, a cancellation that tries to extend access, refund of an old payment while a later period is still paid, shortfall and unmatched reversals, unknown user, and a seeded random storm that keeps `users.credits == SUM(ledger.amount)`.
- Alerts (`app/alerts.py`, log sink only) are sent after commit: `billing_conflicting_event` (critical), `billing_duplicate_period_payment`, `billing_unknown_user`, `billing_unmatched_reversal`, `billing_unknown_subscription`, `billing_reversal_shortfall`, `billing_event_rejected`.
- Not guarded: the vendor's ordering of different events (see PAYMENTS.md), proration, recovery of credits already spent when a reversal arrives (the shortfall is recorded and alerted, not recovered).

### Reconciliation (TESTED LOCALLY, TESTED AGAINST MOCK)
- `maintenance.run_reconcile` pages through users (`RECONCILE_PAGE`), at most `RECONCILE_MAX_USERS_PER_RUN` per run, comparing `users.credits` with the ledger sum. It never writes a balance or a ledger row.
- A suspect is re-read 3 times before it counts (read skew while a transaction commits is not a finding). A confirmed mismatch is logged at ERROR, written once per 24 h to `audit_log` (`reconcile_mismatch`, id and numbers only), alerted (`balance_ledger_mismatch`, critical, throttled per user) and held in `/api/admin/ops` → `reconciliation` and the `reconcile_open_mismatches` gauge until a human fixes the cause. A compensating entry that changes both sides equally cannot hide it.
- Health: `reconcile_last_complete_sweep_timestamp`, `reconcile_last_run_timestamp`, `reconcile_open_mismatches`, `reconcile_users_checked_total`, `maintenance_failures_total{job="reconcile"}`.
- The cursor is in memory: a restart begins a new sweep. A failed run keeps the cursor at the last completed page and alerts `maintenance_job_failed`.
- **Not done:** an automated repair (deliberately), reconciliation against the payment vendor's records (no vendor), real alert delivery.

### Account deletion, cleanup and audit retention (TESTED LOCALLY, TESTED AGAINST MOCK)
- Order (changed): one transaction records a tombstone for each uploaded object, redacts retained audit text and deletes the user (cascading to conversations, messages, files, chunks, ledger, usage, provider calls, sessions, tokens, MFA). Only after commit are `purge_children` and object deletion attempted. Previously objects were deleted BEFORE the database transaction, so a failed transaction could leave a live account whose files were gone, and a storage failure lost the object keys.
- Access: `auth()` requires the user row, so a surviving session row cannot authenticate; the former account cannot log in. Tested by replaying the old cookie and by inserting a ghost session on the mock.
- Deletion of data is **eventual, not instantaneous**, in two places: uploaded objects (deleted right after commit, otherwise retried every `STORAGE_CLEANUP_INTERVAL_S` until the backend confirms; `storage_cleanup_stalled` alerts after 1 h or 5 failed tries) and, on MongoDB only, children created by a transaction that overlapped the deletion (`purge_children` immediately, `sweep_orphans` hourly). S3 versioning, bucket replication and database backups can retain copies beyond these steps: not addressed here and needs the deployment and legal review.
- Retained after deletion, by design: `audit_log` rows with pseudonymous user ids, action, timestamp and amounts/ids (payment and subscription ids, reconciliation numbers). Redacted at deletion: free-text reasons on `adjust_credits`; e-mail addresses used as audit targets are replaced by the user id (the CLI now records ids, not e-mail, from now on). The ledger, usage and provider-call rows are deleted with the account, so Mosaic's own records of what a deleted customer paid are gone: whether tax/accounting rules require keeping them is for counsel.
