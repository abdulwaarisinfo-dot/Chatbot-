# Mosaic status (current)
Last updated 2026-12-03. Every item carries exactly ONE of these labels; where two things are true (for example "passes on SQLite" and "never ran on real MongoDB") they are two rows.
**IMPLEMENTED** (code exists, no passing automated test of its own) · **TESTED LOCALLY** (automated tests pass here against real local components such as SQLite or the filesystem; external services mocked) · **TESTED AGAINST MOCK** (passes only against a stand-in such as `tests/fakemongo.py`; says nothing about the real service) · **VERIFIED AGAINST REAL MONGODB** (passed on a real replica set via `MONGODB_TEST_URI`) · **VERIFIED LIVE** (exercised against the real external service) · **BLOCKED** (needs credentials, infrastructure or approval; the test did not run) · **FAILED**.

**Nothing is VERIFIED AGAINST REAL MONGODB. Nothing is VERIFIED LIVE.** A skipped test is not a passed test.

## Test results (derived from raw output by `tools/test_summary.py`; raw files in `docs/test_output/`)
| Run | Passed | Failed | Skipped | Backend / services |
|---|---|---|---|---|
| Whole suite, SQLite | 627 | 0 | 75 | real SQLite files, real local filesystem; providers, SMTP, S3, payments MOCKED |
| Whole suite, `MOSAIC_TEST_DB=fakemongo` | 608 | 0 | 94 | in-memory MongoDB MOCK; the rest as above |

Skipped, by reason (the same 71 real-MongoDB cases are counted once per run):
- **71 BLOCKED, real MongoDB** (`MONGODB_TEST_URI` unset): 11 tests in `tests/test_mongo_real.py` + 60 cases parametrized as `REAL_MONGODB` in other files. (Older documents said 35, 13+22, 70 or 71; 71 is what `pytest --collect-only` shows.)
- **11 BLOCKED, live providers** (`LIVE_TESTS` / keys unset): 10 in `tests/live/` + 1 that needs `ANTHROPIC_API_KEY`.
- 4 (SQLite run) / 20 (fake-Mongo run): not applicable to that backend by design (SQLite enforces foreign keys; some tests open the SQLite file directly).

Other runs (raw output in `docs/test_output/`): grouped suites (Mongo-specific 147 passed / 75 skipped; credit and financial 110; authentication, authorization, MFA and production config 76; provider adapters 62; billing 98; migration and rollback 52 passed / 38 skipped; parsers, markdown XSS and S3 53): all passed apart from the BLOCKED skips. Repeated 5 times on each backend (credit safety, retry, async retry, reconciliation, deletion, adversarial billing): identical results every time. mypy: clean, 29 files. ruff: clean. Playwright (SQLite): e2e 25, compare 14, library 17, mfa 6, pricing 10, a11y 1, billing UI 6 (2026-12-03, each on a fresh server): all passed. Markdown XSS fuzz: 30,025 inputs, 0 violations. Load test (SQLite, fake providers, one process): all invariants held, 51 chat requests/s for 200 concurrent requests, p95 3.7 s; **not run on MongoDB**.

## Items
| Area | Label | Notes |
|---|---|---|
| Core product (auth, chat, compare, documents, library) | TESTED LOCALLY | no real SMTP, no real-device review |
| Provider adapters (OpenAI, Anthropic, Gemini, DeepSeek) | TESTED LOCALLY | HTTP mocked (`httpx.MockTransport`) |
| Provider adapters against the real APIs | BLOCKED | needs four provider keys with spend caps |
| Anthropic prompt caching | TESTED LOCALLY | real cache hit rates unobserved |
| Credit accounting (reserve, settle, refund, idempotency) on SQLite | TESTED LOCALLY | charge never exceeds reserve; an overrun is absorbed and recorded as `uncovered_micros` |
| Credit accounting on MongoDB (atomicity, double-spend, races) | TESTED AGAINST MOCK | the mock serialises transactions with one lock: it cannot show real write conflicts |
| Credit accounting on real MongoDB | BLOCKED | |
| Database writes and retry back-off off the event loop (`db.atx` / `db.athread`, strict guard in tests) | TESTED LOCALLY | every write in the app runs in a worker thread; the guard raises in tests if one starts on the loop. Reads still run on the loop (see docs/TRANSACTION_AUDIT.md) |
| Transaction retry policy (bounded, jittered, never re-run after an unknown commit) | TESTED AGAINST MOCK | faults are injected at commit time |
| Transaction retry against real write conflicts | BLOCKED | |
| Production start-up refuses unsafe admin MFA settings | TESTED LOCALLY | `ADMIN_REQUIRE_MFA` must be true; `MFA_ENCRYPTION_KEY` must be a valid Fernet key |
| Admin MFA (enrolment, login, recovery codes) | TESTED LOCALLY | needs `MFA_ENCRYPTION_KEY` |
| Scheduled financial reconciliation (`maintenance.run_reconcile`, read-only, never repairs) | TESTED LOCALLY | SQLite |
| Scheduled financial reconciliation on MongoDB | TESTED AGAINST MOCK | |
| Alerting interface (`app/alerts.py`) | TESTED LOCALLY | only a log sink ships; no external monitoring service is connected |
| Billing events and stable payment/period identifiers (`app/billing.py`) | TESTED LOCALLY | SQLite; `SignedJsonProvider` is a signed-JSON contract, **not a vendor integration** |
| Billing events on MongoDB | TESTED AGAINST MOCK | |
| Polar adapter (signature check, event mapping, checkout creation), webhook route per provider, PKR routing, 256 KB body cap | TESTED LOCALLY | against payloads written from Polar's public docs, not from a real delivery. Disputes, plan changes, out-of-order delivery NOT handled |
| Polar adapter against the Polar sandbox / production | BLOCKED | needs your Polar account; checklist in docs/PAYMENTS.md |
| PKR payment provider | BLOCKED | no adapter; no PKR prices |
| Browser acceptance, 41 checks, every user workflow (`docs/ACCEPTANCE_REPORT.md`) | TESTED LOCALLY | real app + DB, SIMULATED AI vendors (`tools/demo_server.py`); `tools/run_acceptance.sh` |
| App never falls back to SQLite in production; engine reported by `/api/health` | TESTED LOCALLY | 7 tests incl. SQLite booby-trapped during a full Mongo-path journey; Mongo side is the mock |
| Billing page: Upgrade button, checkout return banners | TESTED LOCALLY | Playwright desktop + mobile with a stand-in vendor |
| Real-MongoDB harness (preflight, one-command runner, verdict) | TESTED LOCALLY | the preflight, verdict logic and collection (exactly 71 cases) are tested; the runner itself has never reached a real server |
| Live-spend gate (`LIVE_APPROVED_USD`, `tools/live_cost_estimate.py`) | TESTED LOCALLY | blocks every live run unless approved |
| Webhook alert sink (Slack/Discord/JSON), `alert-test`, `check-integrity` CLI | TESTED LOCALLY | against a local HTTP server; never sent to a real Slack/Discord |
| Production config refuses local storage / missing S3 settings / missing boto3 | TESTED LOCALLY | |
| SMTP sender (STARTTLS, implicit TLS, credentials decoding) | TESTED LOCALLY | against a smtplib stand-in |
| Dockerfile, production compose + Caddyfile, `render.yaml`, env template | IMPLEMENTED | parsed by tests; **never built or deployed** (no Docker daemon here) |
| Backup / restore-drill scripts, S3 self-test, Prometheus rules | IMPLEMENTED | scripts syntax-checked; never run against mongodump/mongorestore, a bucket or Prometheus |
| Prices and margins | VERIFIED AGAINST VENDOR PRICE PAGES (no API calls) | docs/PRICE_AND_MARGIN_VERIFICATION.md; margins are simulated, not measured |
| Account and file deletion with deferred object deletion (`app/tombstones.py`) | TESTED LOCALLY | SQLite + local filesystem storage |
| Same, on MongoDB | TESTED AGAINST MOCK | |
| Same, on a real S3 bucket | BLOCKED | |
| Orphan cleanup after account deletion (`purge_children`, `sweep_orphans`) | TESTED AGAINST MOCK | the cascade is not atomic on MongoDB; it is repaired after the fact |
| Stale-reserve reaper | TESTED LOCALLY | SQLite |
| Stale-reserve reaper and its indexes on MongoDB | TESTED AGAINST MOCK | query plans on a real server unverified |
| Monitoring / structured logging | TESTED LOCALLY | no external alerting wired |
| Pricing UI | TESTED LOCALLY | |
| Accessibility | TESTED LOCALLY | automated checks only; no screen-reader or device audit |
| Load / concurrency (SQLite) | TESTED LOCALLY | one process, fake providers |
| Load / concurrency on MongoDB, multi-worker | BLOCKED | |
| Privacy policy (prompt caching, retention) | IMPLEMENTED | not legally reviewed |
| SQLite (development, tests, migration source) | TESTED LOCALLY | schema v10; refused when `APP_ENV=production` |
| PostgreSQL schema (abandoned path) | TESTED LOCALLY | applied on a local PG 16 by the schema test; the app never ran on it |
| S3 storage | TESTED AGAINST MOCK | mocked client; no real bucket; `tools/s3_selftest.py` ready for you to run |
| MongoDB adapter `app/mongo_sql.py` (the production database) | TESTED AGAINST MOCK | |
| MongoDB adapter on a real replica set | BLOCKED | index/partial-index semantics, snapshot isolation, write-conflict labels, retry behaviour, transaction limits unverified |
| MongoDB SQL-dialect audit (every SQL literal parses) | TESTED LOCALLY | parser-level |
| SQLite to MongoDB migration tool and rollback guard | TESTED AGAINST MOCK | |
| Migration tool against a real replica set | BLOCKED | |
| Real-MongoDB suite (71 cases) | BLOCKED | written, never executed |
| Email (SMTP) with a real provider and domain | BLOCKED | |
| Deployment / staging | BLOCKED | none performed; recommendation in docs/HOSTING.md awaits your decision |
| Legal review | BLOCKED | |

**Launch verdict: NOT READY.** The repository-local defects found in review of `471b297` are fixed and tested here. Blockers are all external: the real-MongoDB suite, live provider tests, a payment vendor account and sandbox rehearsal, SMTP/DNS, a bucket, hosting and counsel. One defect found and fixed this session: `tests/live/conftest.py` shadowed `tests/conftest.py`, which would have broken the real-MongoDB runner on your machine (25 collection errors); a regression test now pins it. Earlier phase history in `docs/PHASE*_REPORT.md` is historical.
