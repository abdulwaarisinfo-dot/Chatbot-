# Database migration
Current decision: **MongoDB** is the production database. See docs/MONGODB_MIGRATION.md (status, design, gaps, go-live steps).

Earlier material, kept for history only:
- SQLite versioned migrations (`PRAGMA user_version`, now version 8) still define the schema; `app/mongo_schema.py` is generated from them (`tools/gen_mongo_schema.py`).
- `deploy/schema_postgres.sql` and docs/MIGRATION_POSTGRES_STORAGE.md describe the abandoned PostgreSQL path (schema applied to a real PostgreSQL 16 in `tests/test_postgres_integration.py`; the app never ran on it).
