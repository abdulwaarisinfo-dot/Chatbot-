> **HISTORICAL as of 2026-12-02 (superseded by PHASE_STATUS.md and docs/test_output/).** Test counts, flat-pricing and "caching not implemented" statements below describe earlier states.

# Phase 0 audit — 2026-12-02
Baseline: the audit was written with HEAD `8251ee3` plus UNCOMMITTED working-tree changes (qint hardening, catalogue re-verification, margin simulation, new tests). Those changes were then committed as `11650b1` (parent `8251ee3`; `git show --stat` lists 17 files, +584/-138). There is therefore no discrepancy: 8251ee3 is the audited code baseline, 11650b1 is that baseline plus the audited working-tree changes. Later work (2026-12-02 evening) is listed in docs/IMPLEMENTATION_REPORT.md. Replaces the 2026-11-16 audit, whose open items C1/C2/H1/H2 are closed (see §10). Labels follow PHASE_STATUS.md. Evidence = command run in this session unless stated.

## 1. Repository structure
`app/` (main.py 1,429 lines, engine, credits, pricing, db, auth, providers/ 4 adapters; ~2,630 lines Python), `static/` (HTML/CSS/JS, md.js, icons.svg, self-hosted Inter), `config/catalog.json`, `deploy/` (Dockerfile, compose, Caddy, schema_postgres.sql), `tools/` (margin_sim.py, sqlite_to_postgres.py), `tests/` (unit + `live/` + Playwright e2e), `docs/`. 5 commits, no uncommitted deletions.

## 2. Architecture
Starlette app, SQLite (WAL) with versioned additive migrations (user_version 4), static frontend, provider adapters behind one streaming interface, reserve-then-refund credit ledger, per-attempt `provider_calls` cost rows, local-disk file storage behind an abstraction (S3 code present). Single process assumed (rate limits, per-user concurrency counter). See ARCHITECTURE.md.

## 3. Verified features (TESTED = automated, mocked providers)
Auth (scrypt, hashed sessions, CSRF+Origin), verification/reset flows, account deletion/export, chat streaming/stop/regenerate, conversations (rename/star/archive/search/export), projects, documents (PDF/DOCX/TXT, BM25), compare, synthesis (metered), credit ledger (atomic, idempotent, concurrency-tested), per-call USD cost ledger, retries, catalogue integrity, admin finance, malformed-input fuzz. Evidence: `pytest` 96 passed / 10 skipped; Playwright 25/14/17 on fresh servers (last run before the qint change; frontend unchanged since).

## 4. Partially working
- Chat/compare credits are flat per model: long premium chats cost about $0.0023 per credit vs a $0.002 credit value (docs/MARGIN_SIMULATION.md §2, flagged). Margin remains 82% at the worst case on Pro/600.
- Reasoning-heavy replies are capped by the 1,500-token output limit; truncated or empty answers are possible (empty are refunded; cost still recorded).
- Account export and archive have API and browser tests; export download not checked on a real device.

## 5. Missing
Real provider traffic; SMTP; payments; monitoring/error tracking; backups; MFA; virus scanning; load tests; automated accessibility checks. (Closed since this audit was first written: Anthropic `cache_control`, CPU/time/memory limits on document parsing, usage-based chat credits, GPT-6.2 Sol.)

## 6. Broken
None known at HEAD. Fixed this session: HTTP 500 on malformed `Content-Length`, `before=` (usage, admin users) and `days=` (finance) — `qint()`, tests/test_hardening.py.

## 7. Security weaknesses
See docs/SECURITY_AUDIT.md. Highest: document parsers run in-process with no CPU/memory limit (Medium/High for a public launch); no dependency scan possible offline; rate limits single-process; no MFA.

## 8. Database and migrations
Migrations 1–4 apply cleanly on a fresh DB and on a copy of an older DB (tested; additive only). `deploy/schema_postgres.sql` and `tools/sqlite_to_postgres.py` are IMPLEMENTED, never run — no Postgres server here.

## 9. Provider status
OpenAI, Anthropic, Gemini, DeepSeek adapters: TESTED with `httpx2.MockTransport` only. 10 live tests exist (`LIVE_TESTS=1` plus keys) and have never run: **nothing is VERIFIED LIVE**. Catalogue prices re-read from vendor pages 2026-12-02 (docs only). `gpt-6.2-sol` appears on OpenAI's pricing page and is not catalogued — needs your decision.

## 10. Payment status
BLOCKED. Only a generic HMAC-verified webhook that sets plan/credits. Provider shortlist and fee assumption (5% + $0.50, unconfirmed) in docs/PAYMENTS.md. No account, no approval.

## 11. Testing status
96 passed, 10 skipped (live), mypy clean on 17 files. Browser suites 25/14/17 (mocked providers). Markdown renderer fuzz 30,025 inputs / 0 violations. Not run: live, load, accessibility tooling, real-device.

## 12. Deployment readiness
Dockerfile/compose/Caddy written; Docker daemon unavailable here so the image has never been built. No staging host, domain or TLS. NOT READY.

## 13. Documentation inconsistencies (resolved by inspecting source/tests)
PHASE_STATUS.md tables were stale (still said synthesis flat-priced, no retries, no cost tracking) — rewritten. SECURITY.md risk #1 said no email verification — corrected (default-on, mock mailer only). Old PHASE0_AUDIT open items — closed. docs/TEST_REPORT.md and PHASE_FINAL_REPORT.md predate Phases 2–4; treat docs/IMPLEMENTATION_REPORT.md as current.

## 14. Exact blockers
Provider keys; SMTP+DNS; Postgres; S3 bucket; payment-provider approval; staging server/domain; legal review; real telemetry. Detail, env vars and spend limits: docs/REMAINING_BLOCKERS.md.

## 15. Prioritised roadmap
1. Run live tests with capped keys (unlocks real cost/usage fields, Anthropic caching). 2. Real SMTP + DNS. 3. Isolate document parsing (subprocess + timeout). 4. Staging deploy. 5. Telemetry-based re-run of margin sim, then payment integration after approval. 6. Legal review. 7. Closed beta.
