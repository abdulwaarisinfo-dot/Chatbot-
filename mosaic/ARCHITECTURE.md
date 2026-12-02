# Architecture

Modular monolith: one Python process serves the API, the static frontend and SSE streams.

```
Browser (static HTML/CSS/JS, no build)  --fetch + SSE-->  Starlette app (app/main.py)
                                                           |- security.py   scrypt, sessions, CSRF, rate limit, headers
                                                           |- credits.py    atomic reserve/refund/grant ledger
                                                           |- engine.py     one model call: stream, persist, settle or refund
                                                           |- providers/    openai_compat (OpenAI, DeepSeek), anthropic, gemini
                                                           |- files.py      sniff, extract, chunk, BM25-style retrieval
                                                           `- db.py         backend dispatch: MongoDB (production, via mongo_sql.py) or SQLite (dev/tests)
```

## Key flows
**Chat:** auth + CSRF -> plan/model/limit checks -> reserve credits -> store user message -> stream provider deltas as SSE -> on completion store the assistant message and settle; on error refund.
**Compare:** same, one task per model with an `asyncio.Queue` multiplexing tagged events; a failed model emits its own `error` event while others finish.
**Synthesis:** collects completed answers of a group, sends them (as untrusted data) to the cheapest available model or the chosen one, stores a `synthesis` message, labelled AI-generated in the UI. It is metered: a worst-case bound is reserved, then the charge is trued up to the chosen model's real cost x markup (`credits.settle_to`), never above the reservation.

**Cost capture and retries (`app/engine.py`, `app/pricing.py`):** every provider attempt writes a `provider_calls` row (tokens incl. cached/reasoning, micro-USD cost from the price version in force at request time, estimated flag, latency). Transient failures (5xx, 429, timeout, network) are retried up to `PROVIDER_MAX_ATTEMPTS` only before any output is emitted, under the same request id, so the unique (request_id, kind) ledger rows make a double charge impossible. A mid-stream failure keeps the partial text and charges once; an empty answer is refunded but our cost is still recorded.

**Admin finance (`/api/admin/finance`):** returns `measured` (our tables), `estimated` (vendor list prices x tokens, projected MRR, margin) and `unavailable` (actual revenue; no payment provider connected) as separate sections.
**Documents:** upload -> magic-byte sniff -> extract -> chunk (1200 chars) -> store. At question time only the top 4 BM25-ranked chunks of the user's own files enter the prompt.

## Provider abstraction
Every adapter implements `stream(model, system, messages, max_tokens)` yielding `Delta` / `Usage`. Errors map to a small stable set (`unavailable`, `rate_limited`, `timeout`, `bad_response`, `empty`, `refused`); raw provider errors are logged internally and never sent to clients. Adding a provider = one class + one registry line + one catalog entry.

## Configuration without code changes
`config/catalog.json` (schema 2) holds model credit costs, context limits, capabilities, dated pricing versions (peak and long-context tiers), vendor source URLs, the economics assumptions, plan allowances and feature flags. Model IDs and keys come from environment variables. Admin can enable/disable models at runtime.

## Data model (`app/schema.sql`)
users, sessions, reset_tokens, projects, conversations, messages, files, chunks, ledger (append-only), usage_events, provider_calls, model_settings, webhook_events, audit_log, rate_hits. Every user-owned table carries `user_id` and cascades on user deletion.

## Known architectural limits (honest)
- **Database: MongoDB in production (docs/MONGODB_MIGRATION.md; mock-tested only).** With SQLite (dev/tests) run **one worker**. Per-user in-flight limits are in-process memory either way.
- Database calls are synchronous and run on the event loop (SQLite: measured ~35-40 chat req/s per process; MongoDB: not measured).
- **Postgres port** (not done, not tested): replace `BEGIN IMMEDIATE` with `SELECT ... FOR UPDATE` or keep the guarded `UPDATE`, change `INSERT OR IGNORE` to `ON CONFLICT DO NOTHING`, `AUTOINCREMENT` to `BIGSERIAL`, `?` to `%s`, and move rate limiting to Redis or a table with cleanup. Add RLS only if clients query the DB directly (they do not today).
- Retrieval is keyword-based (BM25-style), not semantic. Upgrade path: embeddings + pgvector.
- Credits are usage-based: reserve up front, settle to real cost (capped at the reserve), refund the unused part. See docs/PRICING_AND_CREDITS.md.

## Round 3 additions
`app/billing.py` (provider-independent billing events), `app/maintenance.py` (reaper and orphan sweep loop), `app/integrity.py` (streaming check, reconcile, purge/sweep), `db.attempts` (bounded transaction retry; see `docs/TRANSACTION_AUDIT.md`).

## Round 4 additions
`db.atx` / `db.athread` (writes in worker threads, shielded for money paths), `app/alerts.py` (alert sinks), `app/tombstones.py` (deferred object deletion), `maintenance.run_reconcile` and `run_storage_cleanup`, billing identifiers in `app/billing.py`. Reads still run on the event loop thread.
