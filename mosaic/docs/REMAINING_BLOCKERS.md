> **HISTORICAL as of 2026-12-02 (superseded by PHASE_STATUS.md and docs/test_output/).** Test counts, flat-pricing and "caching not implemented" statements below describe earlier states.

# Remaining blockers — 2026-12-02
**Current addition (2026-12-02): MongoDB.** The code path exists (docs/MONGODB_MIGRATION.md) but has only run against an in-memory mock. Needed from the owner: a MongoDB replica set (staging), `pymongo` installed, then a full real-server test run, data migration with `tools/sqlite_to_mongo.py`, and relabelling. Until then the money path (credit ledger transactions) is unverified on the target database.

Launch decision: **NO-GO.** Everything below is unverified in the real world.

| # | Blocker | Provider / env var | Where to get it | Unlocks | Financial exposure |
|---|---|---|---|---|---|
| 1 | Provider API keys | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, plus `LIVE_TESTS=1` | each vendor console | 10 live tests, real usage fields, cached/reasoning token check, VERIFIED LIVE | a full live run is cents; set a hard monthly cap ($5–10) in each console and use a dedicated key with no other permissions |
| 2 | SMTP + DNS | `SMTP_URL`; SPF, DKIM, DMARC records | email provider + domain registrar | real verification/reset mail | free tier typically |
| 3 | PostgreSQL | `DATABASE_URL` | managed Postgres | schema_postgres.sql and migration script test | hosting cost; non-destructive plan in docs/DATABASE_MIGRATION.md |
| 4 | Object storage | S3 bucket + credentials per docs/MIGRATION_POSTGRES_STORAGE.md | S3-compatible provider | S3 code path | storage cost; set a bucket lifecycle and budget alert |
| 5 | Payment provider | Paddle / Lemon Squeezy / Dodo, written approval for this business (Pakistan-based seller) | provider onboarding | checkout, subscriptions, refunds | fees (5% + $0.50 assumed, unconfirmed); do not take payments before approval |
| 6 | Staging server + domain | host, TLS | you | deploy test; Docker image never built (no daemon here) | server cost |
| 7 | Legal review | lawyer | you | terms, privacy, refund policy | professional fees |
| 8 | Real token telemetry | needs 1 and a beta | beta users | replace ASSUMED inputs in the margin sim | none |

## Decisions you made 2026-12-02 (done, not blockers)
GPT-6.2 Sol added (6.1 kept); Anthropic caching implemented; parser isolation implemented; usage-based chat credits implemented.

## Still needs a decision or a live check
- **Live verification of Anthropic caching** (BLOCKED on `ANTHROPIC_API_KEY`): `LIVE_TESTS=1 python -m pytest tests/live -q -s -k anthropic_prompt_cache` costs a few thousand Haiku tokens; it is the only thing that can show real `cache_creation_input_tokens` / `cache_read_input_tokens`.
- **Live check of OpenAI `cache_write_tokens`** (BLOCKED on `OPENAI_API_KEY`): the field name is from third-party reports.
- **Chat credit floor**: `economics.chat_floor_fraction` is 1.0 (nobody pays less than the old flat price). Lowering it (e.g. 0.5) makes short chats cheaper and margins lower; your commercial call.
- **UI wording**: the model picker still shows the flat price ("17 cr"); with usage-based pricing that is the typical/minimum. You asked for no UI changes, so it is untouched.
- **Parser sandboxing** beyond rlimits (container, seccomp) belongs to the deployment.

## Offline work still possible
Accessibility pass, load test against fake providers, Postgres/S3 tests if a local server becomes available, admin MFA, monitoring hooks, payment adapter skeleton with mocked webhooks.
