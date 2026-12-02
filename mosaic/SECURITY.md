# Security

## Implemented (each has an automated test unless marked)
- **Secrets:** provider keys only from environment, never returned by any endpoint or logged; `.env` git-ignored; `.env.example` has placeholders. (Reviewed by reading code; no automated secret scan.)
- **Passwords:** scrypt (N=2^15, r=8, p=1), per-user salt, constant-time compare, dummy hash for unknown emails to blunt timing enumeration. Minimum 10 characters.
- **Sessions:** random 256-bit token, only its SHA-256 stored; HttpOnly, SameSite=Lax, `Secure` in production; 14-day expiry; new token every login (no fixation); logout, password reset and account disable revoke sessions. *Tested.*
- **CSRF:** per-session token required in `X-CSRF-Token` on every mutating request, plus Origin check. *Tested.*
- **Authorization:** every query is scoped by `user_id`; foreign IDs return 404. Tested for conversations, projects, files (download, delete, and pulling someone else's chunks into a prompt), and credits. *Tested.*
- **Rate limiting:** login (per IP and per email), signup, password reset, uploads, chat (20/min), daily request cap per plan, concurrent request cap. Stored in the DB. *Tested for login and chat.*
- **Input validation:** pydantic models, body size caps, prompt length cap, LIKE-wildcard escaping.
- **Uploads:** type from magic bytes, not name; executables rejected; zip-bomb guard on DOCX; PDF page cap; size cap per plan; random storage names, `0600`, filenames sanitized, download via owner-checked route as `application/octet-stream` attachment. *Tested.*
- **Prompt injection:** document excerpts and compared answers are wrapped as untrusted data with rules placed first. This reduces but **cannot eliminate** injection risk. No tools or external actions exist for a model to hijack.
- **Billing:** HMAC-SHA256 signature on the raw body, timestamp tolerance (replay), event-id de-duplication, plan activation only via signed webhook or admin; no route activates a plan from a browser redirect. *Tested.*
- **Credits:** atomic guarded update, unique ledger keys, refunds idempotent, 12-thread race test shows no overspend. *Tested.*
- **Headers:** CSP (`default-src 'self'`, no inline scripts/styles), `X-Frame-Options: DENY`, nosniff, Referrer-Policy, Permissions-Policy, HSTS in production, `no-store` on API. Browser run showed no CSP violations. *Tested.*
- **Errors:** generic client messages with stable codes; internals only in structured logs with request IDs. *Tested (provider error text never reaches the client).*
- **Privacy:** conversation, file and account deletion (cascading). No analytics or trackers.
- **Admin:** role set only by server-side CLI; admin routes require role; credit changes and plan changes are written to `audit_log`.

## Remaining risks (not fixed)
1. **Email verification is default-on but has only run against a mock mailer.** Sign-up farming of free credits is limited by verification plus per-IP limits; no captcha. Real SMTP is untested.
2. **Password-reset and verification email need SMTP** (`SMTP_URL`). Without it no email is sent. The send path was not tested against a real server.
3. **No row-level security (MongoDB/SQLite).** Isolation relies entirely on application code. A future endpoint that forgets `user_id` scoping leaks data; keep the cross-user tests growing.
4. **Rate limits key on client IP.** Behind a reverse proxy set uvicorn `--proxy-headers` and `FORWARDED_ALLOW_IPS` to the proxy, or all users share one IP.
5. **Uploads are not virus scanned** and live on local disk, not private object storage.
6. **No MFA, no account lockout alerts, no breached-password check.**
7. **Per-user concurrency counter is per process** (single worker assumed).
8. **Provider data handling is outside our control.** Privacy page says so; DeepSeek is operated from China, which some customers will not accept.
9. **Legal pages are drafts** and need a lawyer.
10. No penetration test, no dependency vulnerability scan (no network), no load test.
11. Admin UI uses browser `prompt()` dialogs; functional but crude.


## Phase 2 review (2026-11-16)
Fixed in this phase:
- **Rate limits behind a proxy** keyed on the socket address would have merged all users into one bucket. Added `TRUSTED_PROXY_HOPS` (right-anchored X-Forwarded-For). Tested with a forged header.
- **Login/sign-up CSRF**: the Origin check only covered authenticated routes; now every JSON route checks it.
- **Account enumeration**: sign-up returned 409 for existing emails (when verification is on, both cases return an identical 202; resend/forgot were already neutral).
- **Unverified farming**: free credits are granted only on verification, idempotently (UNIQUE ledger key). Plus-alias/Gmail-dot dedupe and a disposable-domain list (friction, not a guarantee).
- **Reset tokens**: issuing a new one revokes older ones; using one revokes all and every session.
- **Unbounded storage**: per-user byte and file caps. DOCX zip-bomb guard now sums all entries.
- **Production boot guard**: refuses to start with http base URL, missing SMTP/MAIL_FROM while verification is required.
- Provider HTTP errors now log a truncated vendor error body (internal only) so rejected parameters are diagnosable.
Open / residual:
- DOCX/PDF parsing still trusts zip headers and pypdf; run parsing in a resource-limited subprocess before opening uploads to the public.
- No 2FA, no account lockout beyond rate limits, no per-account password breach check.
- Single-process in-flight and rate-limit state; fine for one worker only.
- Payment webhook is a generic contract, not a vendor adapter (see docs/PAYMENTS.md).
- Dependencies were not audited for CVEs (no network here); run `pip-audit` in CI.
- No external penetration test. "Reviewed by the author" is not an audit.

## Round 3 notes
See `docs/FINANCIAL_POLICY_AND_REVIEW.md` (security review section). Webhooks: HMAC-signed, timestamp-bounded, deduplicated, atomic with their ledger effect. Parser isolation is process-level, not a sandbox. Account deletion keeps pseudonymous ids in `audit_log` (flagged for legal review).

## Round 4 notes (2026-12-03)
- Production start-up refuses to run unless `ADMIN_REQUIRE_MFA=true` (an unrecognised value is an error, never "off") and `MFA_ENCRYPTION_KEY` is a valid Fernet key (the key is never echoed). Development is unchanged. Admin enrolment is still required before admin tools work; losing the key locks enrolled admins out.
- Account deletion and retention: see docs/FINANCIAL_POLICY_AND_REVIEW.md (round 4). Deletion of uploaded objects is eventual; retained audit rows hold pseudonymous ids only.
- Webhooks: stable payment/period identifiers, conflicting re-deliveries rejected and alerted, nothing defaulted (docs/PAYMENTS.md).
