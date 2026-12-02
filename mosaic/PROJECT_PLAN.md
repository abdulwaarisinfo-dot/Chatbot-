# Project plan and implementation log

Product: **Mosaic**, a multi-model AI workspace (chat, side-by-side comparison, synthesis, document chat, credits).
Build date: 2026-11-15 (overnight autonomous build). Target launch in the brief: 2026-11-16. **That date is not realistic** (see LAUNCH_CHECKLIST.md).

## Deviations from the brief (and why)
| Brief | Built | Reason |
|---|---|---|
| Next.js + Tailwind | Starlette (Python) + static HTML/CSS/JS, no build step | Package installs were blocked in the build environment; Next.js could not be installed or tested. |
| FastAPI | Starlette (FastAPI is built on it) | FastAPI was not installed. |
| PostgreSQL / Supabase + RLS | SQLite (WAL) with SQL kept portable | No Postgres server available. Authorization is enforced in application code and tested; there is **no RLS**. |
| Private object storage + signed URLs | Private local disk, randomized names, owner-checked download route | No object storage available. |
| Inter font | System font stack with Inter first | CSP is `'self'`, and no font file could be downloaded. |

## Phases
| Phase | Status |
|---|---|
| 1 Foundation (schema, auth, security middleware) | Done, tested |
| 2 Main experience (landing, app shell, chat UI, history) | Done, browser-verified |
| 3 AI engine (4 provider adapters, streaming, compare, synthesis) | Done; adapters tested against **fake transports only** |
| 4 Product features (projects, files, document chat, credits) | Done, tested |
| 5 Commercial (plans, entitlements, webhook contract, admin) | Done; **no live payment gateway** |
| 6 Quality (security review, tests, SEO) | Done within limits; see SECURITY.md |
| 7 Launch (deploy config) | Docs and Dockerfile written; **not deployed, Dockerfile untested** |

## Implementation log (decisions that matter)
- Credits are **reserved up front** with one guarded `UPDATE ... WHERE credits >= cost` inside `BEGIN IMMEDIATE`, then refunded if no output was produced. Ledger rows are unique on `(request_id, kind)`, so retries cannot double charge or double refund.
- Stopping a stream **after** output has started keeps the charge (otherwise stopping instantly would give free usage); stopping before any output refunds.
- Each compare model reserves and refunds independently; a failed model never blocks or charges for the others.
- Model IDs live in environment variables (`*_MODEL_MAIN`). A model is shown to users only if its API key **and** model ID are set and an admin has not disabled it.
- Uploaded document text is wrapped in `<document_excerpts>` with rules placed before it telling the model to treat it as untrusted data.
- Pagination uses a composite keyset cursor (`updated_at_id`). An earlier timestamp-only cursor skipped rows; found by test and fixed.
- No public admin signup. Admins are created with `python -m app.cli make-admin EMAIL`.

## Round 3 (2026-12-02)
Done locally: route-level transaction retry, maintenance loop, ledger invariant and schema v9, provider-independent billing events, streaming integrity check, lint config. Remaining, all external: real-MongoDB suite, live provider tests, payment vendor, SMTP, staging, counsel. See `PHASE_STATUS.md`, `docs/TRANSACTION_AUDIT.md`, `docs/FINANCIAL_POLICY_AND_REVIEW.md`.
