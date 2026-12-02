# Transaction audit

Status labels used in this file: **IMPLEMENTED**, **VERIFIED LOCALLY** (SQLite and `tests/fakemongo.py`), **BLOCKED** (needs `MONGODB_TEST_URI`), **NOT VERIFIED AGAINST REAL MONGODB**.
Nothing here is verified against a real replica set. The mock serialises every transaction behind one lock, so it cannot produce a real write conflict. Retry *logic* is tested by fault injection (`tests/test_tx_retry.py`), not by real contention.

## Execution model (changed 2026-12-03)
Every database WRITE and its retry back-off now runs in a worker thread, never on the asyncio event loop thread.
- Async handlers call `await db.atx(path, fn)` (the transaction body is a closure `fn(conn)`; same retry rules as `run_tx`) or `await db.athread(fn, ...)` for existing synchronous helpers (`auth`, `audit`, `credits.*`).
- Money paths use `shield=True` (anyio shield scope): a client disconnect or Stop cannot abandon a reserve/settle/refund/webhook after its thread has started. The worker thread cannot be interrupted, so the commit or abort still happens; shielding means the caller still learns the result and finishes its bookkeeping (for streams, `finalize` always runs).
- `mongo_sql.guard_loop()` is called at every transaction start. It counts `db_tx_on_event_loop_total`, and with `MOSAIC_STRICT_LOOP=1` (set for the whole test suite) it raises, so a write that is not offloaded fails a test. `_pause` never sleeps on the loop thread: if it is ever reached there it skips the pause and counts `db_backoff_skipped_on_loop_total`.
- **Not offloaded: reads.** `db.read(...)` blocks (SQLite file read or one MongoDB round trip, no back-off, no retry) on the loop thread in the handlers that use it. This is a known scalability limit, not a correctness problem. With MongoDB each read is a network round trip, so a slow database can still delay unrelated requests. NOT MEASURED on a real MongoDB.
- Default thread pool: `min(32, cpu + 4)` workers shared by all offloaded work (hashing, mail, parsers, database). Heavy concurrent write bursts queue behind it. Not tuned.
- Tests: `tests/test_async_retry.py` (loop-lag probe during back-off, another request completing while one backs off, exhaustion, unknown commit never re-run, strict guard, cancelled stream still settles once). The existing `tests/test_tx_retry.py` covers the retry policy at route level.

## Retry rules (app/mongo_sql.py, app/db.py)

| Outcome | Behaviour |
|---|---|
| `TransientTransactionError` | The body re-runs, at most 6 attempts, jittered back-off capped at 0.25 s per pause. |
| `UnknownTransactionCommitResult` | Only the *commit* is retried (4 tries). If still unknown, `CommitUnknown` is raised and the body is never re-run. |
| Attempts exhausted | `TxExhausted` → HTTP 503 `busy`; counted in `db_tx_retries_total`. |
| `CommitUnknown` | HTTP 503 `outcome_unknown`. The client must not assume either result. |
| Duplicate-key | Pre-checked by the adapter (a real duplicate would abort the transaction). Surfaces as `IntegrityError`; never retried. |
| SQLite | Single writer; `attempts()` yields once. |

A transaction body (a `db.atx` closure, or the older `for _attempt in db.attempts(...)` form in synchronous helpers) is safe to re-run only if it is **DB-only and uses values fixed before the call** (ids, timestamps, hashes, tokens). Anything with an external side effect (provider call, email, file I/O) stays outside the loop.

## Paths
Rows that say `db.attempts` describe the original loop form; in async handlers the same body is now a `db.atx` closure (same rules, run in a worker thread). `db.attempts` remains only in synchronous helpers (`auth`, `audit`, `start_session`, `issue_verify_token`, `new_conversation`, engine `finalize`) that are themselves called through `db.athread`.


| Path | Mechanism | Re-run safe? | Why |
|---|---|---|---|
| signup, verify_email, issue_verify_token, forgot, reset | `db.attempts` | Yes | Ids/tokens/hashes are generated before the loop. Email is sent after commit. A lost `CommitUnknown` can leave a user who must retry; the unique email key prevents duplicates. |
| start_session, logout, auth (session touch) | `db.attempts` | Yes | Idempotent upsert/delete keyed by a pre-generated token. |
| mfa_setup / enable / disable, check_admin_mfa | `db.attempts` | Yes | Secrets and codes are computed outside; writes are keyed by user id. |
| set_preferences, conv_patch, conv_delete, projects_*, files_upload/delete, select_response, new_conversation | `db.attempts` | Yes | Keyed writes with ids fixed before the loop; deletes are naturally idempotent. File bytes are written before and cleaned up on failure (storage is outside the DB transaction). |
| delete_account | `db.atx`, then `integrity.purge_children`, then object deletion | Yes (tx), repair after | One transaction reads the file keys, writes tombstones, redacts retained audit text and deletes the user. The cascade is not atomic against overlapping transactions on MongoDB: `purge_children` repairs after the commit and `sweep_orphans` periodically; objects are deleted after commit and retried via tombstones. `auth()` requires the user row, so orphan sessions never authenticate. A purge or storage failure is logged (`purge_children_failed`, `storage_delete_deferred`), never silent. |
| chat, compare (reserve) | `credits.reserve` via `run_tx` | Yes | UNIQUE(request_id, kind) makes a re-run a no-op; balance check and debit are in one tx. |
| engine.generate: settle / refund | `credits.settle_to`, `credits.refund` | Yes | Same uniqueness; refund sets reserve `status='refunded'`; `settle_to` is capped at the reserved amount. |
| engine.finalize message save | `db.attempts` inside try/except | Yes, and failure is contained | On `TxExhausted`/`CommitUnknown` the credit result is already settled; the message save failure is logged (`message_save_failed`) and counted (`message_save_failures_total`). The user keeps the streamed reply; it is not in history. This is a known loss window, not a double charge. |
| credits.grant, refresh_period | `run_tx` | Yes | Grant is keyed by `request_id`; period reset checks the period start inside the tx. |
| billing webhook (`apply_event`) | `run_tx` | Yes | Dedupe row (`webhook_events`) + grant + plan change + audit row commit together. A re-run after a lost race sees the dedupe row and answers `duplicate`. If the commit result is unknown, the provider's retry hits the same dedupe row. |
| admin_user_update, admin_model | `db.attempts` | Yes | Absolute sets plus audit row; adjustments go through `credits.grant` with a deterministic id. |
| reap_stale_reserves | per-batch `run_tx` | Yes | Each reserve is refunded through `credits.refund` (idempotent). Bounded batches, index-driven. |
| purge_children / sweep_orphans | per-batch `run_tx` | Yes | Deletes are idempotent; sweep aborts on guard breach (`SweepAborted`) rather than deleting on a suspicious scan. |
| cli.py admin commands | plain `db.tx` | **No retry** | Operator-run, one-shot. A failure is shown to the operator, who re-runs consciously. |
| `db.read` | snapshot read | n/a | No writes. Runs on the loop thread (see Execution model). |
| reconciliation job (`maintenance.run_reconcile`) | worker thread; reads only, plus one audit insert per newly confirmed mismatch | Yes | Read-only against balances. The cursor advances only after a full page was checked. The audit insert is guarded by a 24 h existence check. |
| storage cleanup (`tombstones.process`) | worker thread | Yes | Deleting an object twice is harmless; the tombstone row is removed only after the backend call returned. |
| account / file deletion | `db.atx` | Yes | Reads the keys inside the transaction and writes tombstones in the same transaction as the deletion; objects are deleted after commit. |

## Known limits
- A request that gets `outcome_unknown` can still have committed. Reserve/settle/refund and webhooks are idempotent, so a client retry is safe for those; for sign-up-style writes the unique key makes the retry fail cleanly, not duplicate.
- Large cascade deletes run inside one transaction; Mongo's transaction size/time limits are **NOT VERIFIED**.
