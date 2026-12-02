> **HISTORICAL as of 2026-12-02 (superseded by PHASE_STATUS.md and docs/test_output/).** Test counts, flat-pricing and "caching not implemented" statements below describe earlier states.

# Phase 2 implementation report (2026-11-16)

**Production readiness: NOT claimed.** Live provider calls, payments, email delivery, staging deployment and the Postgres port
are unverified because they need your credentials or approval, or infrastructure unavailable in the build environment.

## Evidence
| Check | Result | Kind |
|---|---|---|
| pytest | 49 passed, 10 skipped | MOCKED providers (httpx MockTransport). Not evidence the vendors accept our requests. |
| tests/live (10 tests) | **Skipped, not run** (no keys, build sandbox has no outbound network) | Real HTTP, no mocks, written but never executed. |
| mypy | clean (16 files) | static |
| Playwright e2e (desktop/tablet/mobile) | 25 + compare suite passed | fake providers |
| `deploy/smoke.sh` | passed vs a local production-mode process over http | local only, not a deployment |
| Docker / compose / Caddy files | **never built** | no Docker daemon |
| PostgreSQL schema + real copy | **untested** (dry run only) | no server |
| S3 storage | **untested** | no bucket |

## What changed
1. **Provider verification** (official docs, see `sources` per model in `config/catalog.json` for URLs). Catalog now holds real IDs: gpt-6-luna, gpt-6.1-sol,
   claude-haiku-5-5, claude-sonnet-5-5, gemini-3.5-flash-lite, gemini-3.8-flash, deepseek-flash. Opus/Fable/GPT-6 Astra/Gemini 4 Argon/DeepSeek V4 Pro
   exist but were left out on cost grounds; add them via the catalog if wanted. OpenAI adapter now sends `max_completion_tokens` (`max_tokens` is deprecated and
   unsupported on reasoning models); DeepSeek keeps `max_tokens`. Provider 4xx errors now log the vendor's message internally.
   **Unverified against live APIs:** whether the 1,500-token cap leaves room for visible text after thinking tokens on every model. The first live test checks exactly this.
2. **Credits**: recalculated from list prices (docs/PRICING_AND_CREDITS.md). Pro 600 recommended; 1,000 only after telemetry. Dated price steps supported (`credits_schedule`); Gemini 3.8 Flash rises 7 -> 13 on 2027-01-01.
3. **Payments**: researched only; no integration, `payments_enabled` remains false (docs/PAYMENTS.md).
4. **Migrations**: versioned additive SQLite migrations, storage interface, Postgres schema and copy tool (docs/MIGRATION_POSTGRES_STORAGE.md). App still runs on SQLite.
5. **Email verification and recovery**, neutral responses, resend with link rotation, idempotent credit grant, alias and disposable-domain controls.
6. **Security review**: seven fixes, residual risks listed in SECURITY.md.
7. **Staging package**: compose, Caddy (SSE-safe), env template, smoke script.

## Things I would challenge
- The cost model's token mix and thinking multiplier are guesses. Margins above ~80% rest on them.
- 600 credits is ~35 premium answers. If the pitch is "every top model", the economics and the promise conflict.
- The generic webhook is not a gateway integration. Expect real work once a vendor approves you.
- Email deliverability (SPF/DKIM/DMARC) can silently kill sign-ups; verification now makes that fatal, which is why production refuses to boot without SMTP.

## Needed from you
**Credentials**
1. API keys: OpenAI, Anthropic, Gemini, DeepSeek (set spend caps in each console first).
2. SMTP account + sending domain with SPF/DKIM (Postmark, Resend, SES...).
3. VPS + domain (or authorization to create them) for staging, and Cloudflare/R2 bucket if you want object storage now.
4. Payment provider application results (Paddle and/or Lemon Squeezy), then sandbox keys and webhook secret.
**Manual actions / approvals**
5. Authorize spending (live tests are a few cents; staging VPS/domain are recurring).
6. Run: `LIVE_TESTS=1 OPENAI_API_KEY=... ANTHROPIC_API_KEY=... GEMINI_API_KEY=... DEEPSEEK_API_KEY=... python -m pytest tests/live -q -s` and send me the output (or give me a sandbox with network access).
7. Decide Pro allowance (600 vs 1,000) and premium-model positioning.
8. Lawyer review of Terms, Privacy and refund policy; accountant for Pakistani tax on payouts.
9. Provide staging access so I can deploy, run `deploy/smoke.sh`, and test SSE through Caddy.
