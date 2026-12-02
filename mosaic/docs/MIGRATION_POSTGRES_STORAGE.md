> **HISTORICAL (superseded 2026-12-02).** PostgreSQL schema verified on a real local server; S3 tested with a mocked client; the app still runs on SQLite. Target database is now MongoDB: see MONGODB_MIGRATION_PLAN.md.

# SQLite -> PostgreSQL and local files -> private object storage

## Status
| Piece | State |
|---|---|
| Versioned, additive SQLite migrations (`PRAGMA user_version`) | Implemented and tested (existing data preserved; idempotent). |
| `app/storage.py` interface + LocalStorage | Implemented, wired into upload/download/delete, covered by existing tests. |
| S3-compatible storage | **Written, untested** (needs boto3 and a real private bucket). |
| `deploy/schema_postgres.sql` | **Hand-translated, untested** (no Postgres server was available). |
| `tools/sqlite_to_postgres.py` | `--dry-run` tested. Real copy **untested**; non-destructive and transactional. |
| Running the app on PostgreSQL | **Not done.** `app/db.py` uses sqlite3 directly: `?` params, `BEGIN IMMEDIATE`, `INSERT OR IGNORE`, `PRAGMA`, `sqlite3.Row`. |

## Why the runtime port was not attempted
Credit accounting depends on `BEGIN IMMEDIATE` plus a guarded UPDATE for race-free reserve/refund. The Postgres equivalent
(`SELECT ... FOR UPDATE` or the same guarded UPDATE under READ COMMITTED) must be proven with concurrency tests against a real
server. Shipping an untested port of the money path is the wrong trade. SQLite in WAL mode on one instance is adequate for the
launch scale this deployment targets (single worker); move when you need more than one instance.

## Port checklist (needs a Postgres server)
1. Add `app/db_pg.py` with the same `tx/read/connect` surface (psycopg, `%s`, dict rows); translate `INSERT OR IGNORE` to `ON CONFLICT DO NOTHING`.
2. Replace `BEGIN IMMEDIATE` reasoning in `credits.py`; rerun `tests/test_ai.py` concurrency tests against Postgres.
3. Rehearse: `tools/sqlite_to_postgres.py --sqlite data/mosaic.db --pg $SCRATCH_URL`, compare counts and credit sums.
4. Cut over in a maintenance window: stop app, final copy, switch `DATABASE_URL`. SQLite file stays untouched as the rollback.

## Object storage steps
1. Create a **private** bucket (block all public access, default encryption). R2/B2/S3 all work.
2. `pip install boto3`; set `STORAGE_BACKEND=s3`, `S3_BUCKET`, `S3_ENDPOINT` (non-AWS), `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`.
3. Copy existing files (keys are unchanged, so DB rows need no update): `aws s3 sync data/uploads s3://BUCKET --endpoint-url ...`. Keep the local copy until verified.
4. Downloads are proxied through the app (auth check first); the bucket is never public.
