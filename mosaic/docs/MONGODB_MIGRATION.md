# MongoDB as the database (decision 2026-12-02)

MongoDB is the required production database. **Status: TESTED AGAINST MOCK. Not VERIFIED AGAINST REAL MONGODB. Not VERIFIED LIVE. Production readiness is NOT claimed.**
No mongod, pymongo or network existed where this was built. A real-replica-set suite exists (`tests/test_mongo_real.py`, plus real-parametrized cases in `test_mongo_backend.py` and `test_mongo_audit.py`) but is BLOCKED until `MONGODB_TEST_URI` is set; it has never run.

## Labels per component
| Piece | File | Label |
|---|---|---|
| SQL-dialect to pymongo adapter | `app/mongo_sql.py` | TESTED AGAINST MOCK (parser covered by TESTED LOCALLY) |
| Schema generated from the SQLite DDL (drift-tested) | `app/mongo_schema.py`, `tools/gen_mongo_schema.py` | TESTED LOCALLY |
| Backend dispatch, production guard | `app/db.py`, `app/config.py`, `app/main.py` | TESTED LOCALLY |
| Credit paths via `db.run_tx` with pre-checks | `app/credits.py` | TESTED AGAINST MOCK |
| Referential/ledger integrity checker | `app/integrity.py` | TESTED AGAINST MOCK |
| Migration tool | `tools/sqlite_to_mongo.py` | TESTED AGAINST MOCK |
| Real-server suite (71 cases) | `tests/test_mongo_real.py` + `[REAL_MONGODB]` parameters elsewhere | IMPLEMENTED; BLOCKED |
| In-memory pymongo stand-in | `tests/fakemongo.py` | MOCK (global lock + undo log; proves nothing about real isolation or index behaviour) |

## Audit findings of 2026-12-02 (all fixed, each with a regression test in `tests/test_mongo_audit.py` / `test_mongo_migration.py`)
- **NULL semantics** differed from SQL: `col != v`, `NOT IN`, `= NULL` now follow three-valued logic.
- **Pagination**: `ORDER BY` now always adds a `_rowid` tie-break, so keyset pagination cannot skip/duplicate rows with equal sort keys.
- **Settle race (money)**: a full-amount settle left no marker, so a concurrent lower settle could still refund. Fixed with a `complete` status check; 25/25 repeat runs. (Also affected the SQLite baseline, intermittently.)
- **Rate limiter** over-admitted under concurrency; now admit-then-check, withdraw if over.
- **Single-use tokens** (reset, verify): atomic `used=0 -> 1` gate with `rowcount` check.
- **Webhook**: swallowed a duplicate-key error inside a Mongo transaction (which aborts it, causing a 500); now `run_tx` + duplicate pre-check.
- **Engine inserts** (`provider_calls`, `usage_events`) now run in `run_tx`.
- **Admin credit adjustments** accept an optional `idempotency_key`; a replay returns `{"applied": false}` and is not audited twice.
- **Unsupported SQL** raises `NotSupported`; a test parses every SQL literal in the app against the dialect.
- JOINs/subqueries on hot paths (auth, projects, conversation search, admin finance) replaced by simple selects.
- **Migration tool rewritten** (below). The old one: dry-run created schema, no crash recovery, could mix into a non-empty target.

## Audit round 2 (rollback data-loss P0 and follow-ups)
- **P0 fixed: rollback compared only collection counts.** A delete plus an insert after cutover (same count), an updated balance or an edited ledger amount would not have blocked a rollback that then wiped the whole dataset. Rollback now (1) compares every MongoDB document with its source row by `_rowid` and a content hash of all columns (ids, timestamps, every field), (2) requires the SQLite file to still match the fingerprint stored in the marker, (3) reports inserted / updated / deleted per collection, (4) refuses on any difference, (5) deletes only with `--force-discard-new-data`, after printing exactly what is destroyed, (6) deletes only documents of the 17 application collections (by `_id`), their own id counters and the marker, never other collections or counters, (7) never opens SQLite for writing, (8) requires `--confirm-database` equal to the target database and a marker whose source fingerprint matches the file you supply. `--rollback-plan` prints the analysis and writes nothing. A crash mid-rollback leaves the marker `rolling_back`; re-running finishes it. Rows written *during* the rollback are not deleted and make it exit 1: stop the application first.
- **Foreign keys are now checked on insert** (read-only parent lookup, as SQLite does), so a child of a parent deleted before the insert's snapshot is refused.
- **Cascade-delete race (not atomic by construction)**: a transaction that overlaps a parent's deletion can still commit a child the cascade never saw (MongoDB snapshot transactions do not detect read-write conflicts). Writing a parent on every child insert would prevent it but makes every chat conflict on the user document, so the design is repair instead: `integrity.purge_children` runs right after account deletion; `python -m app.cli sweep-orphans` (schedule hourly) deletes or detaches orphans for every foreign key, reading children before parents so a newly created parent can never be mistaken for missing. Window: orphan rows can exist for up to one transaction lifetime plus the sweep interval; they are unreachable (user-scoped queries, deleted sessions) but not yet erased.
- **Retry semantics aligned with PyMongo**: only `TransientTransactionError` re-runs the whole body. `UnknownTransactionCommitResult` retries just the commit (4 tries) and then surfaces to the caller; the body is never re-run, because the commit may have applied.
- **Reaper**: a refunded reserve now leaves `status='pending'` (healing legacy rows on first touch), and the reaper reads only pending reserves older than the cutoff via `ledger(kind,status,created_at)`, oldest first in batches of 500, instead of every refund ever issued.
- Indexes asserted by tests: `ledger(kind,status,created_at)`, `ledger(request_id,kind)` unique, `messages(user_id,conversation_id)`, `messages(conversation_id,created_at)`. Message `LIKE` search still scans the user's own messages (regex); it cannot use an index.

## Migration and rollback procedure
Keep the SQLite file as the rollback source of truth. Never edit it. Stop the app (or put it in maintenance) so SQLite stops changing; the tool fails with exit 3 if the source changes while it runs.
```
# 0. replica set + driver (see next section); take a mongodump/snapshot of the target cluster first
# 1. rehearse on STAGING first, never directly on production
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --dry-run          # zero writes
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --confirm-database mosaic
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --verify-only
# crash / interrupted? the marker stays in_progress. A plain re-run is refused. Continue with:
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --confirm-database mosaic --resume
# 2. cut over: start the app with MONGODB_URI (+ MONGODB_DB), APP_ENV=production
# 3. rollback: first look, then act (stop the application first)
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --rollback-plan      # writes nothing
python3 tools/sqlite_to_mongo.py --sqlite data/mosaic.db --mongo "$MONGODB_URI" --confirm-database mosaic --rollback
```
Rollback AFTER cutover: refused (exit 2) if ANY document differs from the migrated source row, or SQLite changed since the migration. The plan lists what differs per collection. Export what you need, then `--force-discard-new-data` destroys exactly the listed post-cutover changes (inserts and updates; deletions are simply not restored). SQLite is never modified; running the app on SQLite again is only valid outside `APP_ENV=production`.
Safeguards: target must be empty or carry this tool's marker; `--confirm-database` must equal `MONGODB_DB`; resume only against the same source fingerprint, never overwrites a differing row; verification covers per-collection counts and content digests (ids, timestamps, all fields, all ledger rows), counters >= max id, unique/partial indexes, per-user balance and ledger sums, and no new integrity issues. Marker turns `complete` only after verification passes. Exit codes: 0 ok, 1 verification failed, 2 refused, 3 source changed.
Tested (MOCK; the same tests are the `[REAL_MONGODB]` cases): dry-run no writes, crash then resume without duplicates, blind re-run refused, different/changed source refused, tampered row refused, verify catching changed balance / missing ledger row / lost unique index, source file byte-identical, foreign data never touched, rollback guards, source still usable after rollback. See `tests/test_mongo_migration.py`.

## Connecting a real MongoDB replica set
Transactions need a replica set (Atlas, or self-hosted); a standalone mongod will not work.
```
pip install 'pymongo>=4.7'
# local throwaway replica set for testing ONLY (example, not run here):
mongod --replSet rs0 --dbpath /tmp/rs0 --port 27017 --bind_ip 127.0.0.1 &
mongosh --eval 'rs.initiate({_id:"rs0",members:[{_id:0,host:"127.0.0.1:27017"}]})'
# integration tests (each test makes and drops its own mosaic_test_<random> database; never point at production):
export MONGODB_TEST_URI="mongodb://127.0.0.1:27017/?replicaSet=rs0"
python3 -m pytest tests/test_mongo_real.py tests/test_mongo_backend.py tests/test_mongo_audit.py tests/test_mongo_migration.py tests/test_mongo_hardening.py -v -rs     # expect 0 skipped
# application:
export APP_ENV=production MONGODB_URI="mongodb+srv://USER:PASS@cluster.example.mongodb.net/" MONGODB_DB=mosaic MONGODB_MAX_POOL=50
```
Credentials come from the environment only; the URI is never logged. Only after the real suite passes may components be relabelled VERIFIED AGAINST REAL MONGODB.

## Design decisions
- Adapter instead of rewriting ~130 call sites; unsupported SQL fails loudly.
- A duplicate-key error aborts a real MongoDB transaction: credit paths pre-check unique keys; a lost race raises `TxRetry` and `run_tx` re-runs (jittered backoff, 8 attempts; commit retried on `UnknownTransactionCommitResult`). **This premise is exactly what the real suite tests.**
- `_counters` run outside transactions (no hot-document conflicts); ids may have gaps, never duplicates.
- Partial unique indexes on nullable columns; client options `w=majority`, majority read concern, snapshot transactions, 5 s server selection.

## Known gaps and risks
1. No real-server verification of isolation, write conflicts, index behaviour or retry (the main risk, in the money path).
2. CHECK constraints are not enforced. FKs are checked on insert, but cascade delete is emulated and not atomic against overlapping transactions; repaired by `purge_children` / `sweep-orphans` (see round 2). `integrity.check` loads parent key sets into memory: fine for thousands, not millions.
2b. Most routes use plain `db.tx` (no automatic retry). A write conflict there surfaces as a 500; only credit, webhook and engine paths use `run_tx`. Conflicts need two writers on the same document, rare outside credits.
3. `LIKE` search is a case-insensitive regex scan (conversation search is capped at 1000 matching messages). Atlas Search or a text index is needed at scale.
4. Admin finance/metrics aggregate in Python over raw rows: fine for thousands, not millions; move to `$group` pipelines.
5. `reap_stale_reserves` reads all refunds; needs an index-backed query at scale. Very large cascade deletes run in one transaction and could exceed the 60 s transaction limit.
6. Only duplicate-key and transient labels are mapped; other driver errors surface as 500s.
7. Load tested on SQLite only; multi-process behaviour on MongoDB unmeasured.
8. SQLite stays in the code for development, tests and as the migration source.

## Round 3 additions (TESTED AGAINST MOCK; real-server runs BLOCKED)
- **Schema v9.** The ledger `kind` CHECK gains `period_expire` and `reversal` (SQLite migration `_m9_ledger_kinds` rebuilds the table preserving rows and ids; tested). MongoDB does not enforce CHECK, so a wrong kind would be accepted there: validation is in application code only. `tools/sqlite_to_mongo.py` requires `user_version == SCHEMA_VERSION`, so **a v8 SQLite source must first be migrated, on a copy**, with the app's own migrator.
- **Route retry.** See `docs/TRANSACTION_AUDIT.md`. Unknown commit results are never re-run.
- **Maintenance.** Reaper and paged two-phase orphan sweep run in-process (`REAPER_INTERVAL_S`, `ORPHAN_SWEEP_INTERVAL_S`); the sweep refuses to delete when its sample looks wrong (`SweepAborted`). Manual: `python -m app.cli sweep-orphans`.
- **Integrity.** `integrity.check` streams in pages; `reconcile_balances` compares each balance with its ledger sum.
- **Still unverified on a real server:** write-conflict behaviour, transaction size/time limits for large cascade deletes, query plans for the `LIKE`-style search (a regex scan; fine at beta size, not at scale).

## Round 4 (schema v10)
- Schema v10 adds `storage_tombstones` (deferred object deletion). SQLite sources at v8 or v9 must be migrated, on a copy, with the app's own migrator before `tools/sqlite_to_mongo.py` (which requires `user_version == SCHEMA_VERSION`). The table is empty after migration.
- Real-server cases: 71 (11 in `tests/test_mongo_real.py` + 60 `REAL_MONGODB` parameters), all BLOCKED. Earlier figures of 35, 13+22 and 70 were wrong or stale.
- All writes now run in worker threads (docs/TRANSACTION_AUDIT.md). `MONGODB_URI` connections are used from many threads: PyMongo's client is thread-safe; this is NOT VERIFIED against a real server.
