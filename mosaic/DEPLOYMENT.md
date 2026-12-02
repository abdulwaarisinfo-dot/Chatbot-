> **2026-12-03:** production deployment now starts from `docs/HOSTING.md` (recommendation, awaiting your decision), `deploy/production.env.example`, `deploy/docker-compose.production.yml` or `render.yaml`, `docs/S3_SETUP.md`, `docs/EMAIL_SETUP.md`, `docs/MONITORING.md`, `docs/BACKUP_AND_RECOVERY.md`. The older `deploy/*staging*` files are SQLite-era and are NOT the production path. Nothing here has been deployed.

# Deployment

**Status: not deployed. Nothing here was run against production infrastructure.** The app was smoke-tested locally with `APP_ENV=production` (boots, serves HTTPS-only headers, sets `Secure` cookie).

## Requirements
Any host that can run one long-lived Python 3.13 process with a persistent disk, TLS in front, and response streaming not buffered (e.g. a VPS or a container platform with volumes). Serverless platforms with ephemeral disks will lose the SQLite DB and uploads.

## Steps
1. Provision a host with a persistent volume. Install Python 3.13.
2. `pip install -r requirements.txt` (versions are the ones tested).
3. Set the environment variables (ENVIRONMENT_VARIABLES.md). Generate `BILLING_WEBHOOK_SECRET` with `python -c "import secrets;print(secrets.token_urlsafe(48))"`.
4. Run: `uvicorn app.main:app_factory --factory --host 127.0.0.1 --port 8000 --proxy-headers --workers 1`
   The schema is created automatically on start (`CREATE TABLE IF NOT EXISTS`). There is no migration framework yet; schema changes need hand-written migrations.
5. Put a TLS reverse proxy in front (Caddy or nginx). Disable response buffering for `/api/chat`, `/api/compare`, `/api/synthesize` (nginx: `proxy_buffering off;`). Set `FORWARDED_ALLOW_IPS` to the proxy IP.
6. Create the first admin: register normally, then `python -m app.cli make-admin you@example.com` on the server.
7. Set `MONGODB_URI` (replica set) and back up with your MongoDB provider's snapshots/`mongodump`, plus `UPLOAD_DIR`. SQLite (`DATABASE_PATH`) is for development only. Migrate existing data with `tools/sqlite_to_mongo.py` (docs/MONGODB_MIGRATION.md).
8. Smoke test: `/api/health`, sign up, send a chat, compare (grant yourself Pro in the admin UI), upload a PDF, delete the account.

A `Dockerfile` is included but **untested** (no Docker daemon was available).

## Domain
Point an A/AAAA record at the host, let the proxy obtain a certificate, set `APP_BASE_URL` to the final `https://` origin (CSRF and sitemap depend on it).


## Staging (Phase 2) - NOT yet deployed
Files: `deploy/docker-compose.staging.yml`, `deploy/Caddyfile`, `deploy/staging.env.example`, `deploy/smoke.sh`. None of the Docker
files have been built (no Docker daemon in the build environment). The smoke script was verified against a local production-mode
process only. Needs from you: a VPS, a domain with an A record, SMTP credentials, provider keys. Backups: snapshot the `mosaic-data` volume.

## Round 3 notes
New env vars: `BILLING_PROVIDER`, `REAPER_INTERVAL_S`, `ORPHAN_SWEEP_INTERVAL_S` (see `ENVIRONMENT_VARIABLES.md`). Run one app process per sweep schedule or accept duplicate sweeps (they are idempotent). Migrate a v8 SQLite source to v9 on a copy before `tools/sqlite_to_mongo.py`. Staging is not done.

## Round 4 notes (2026-12-03)
- Start-up refuses to run in production without: https `APP_BASE_URL`, `MONGODB_URI`, `MAIL_FROM`, SMTP when verification is on, `ADMIN_REQUIRE_MFA=true`, a valid `MFA_ENCRYPTION_KEY`.
- Schema is v10. New periodic jobs (all in-process, all safe to run in several processes): `RECONCILE_INTERVAL_S`, `STORAGE_CLEANUP_INTERVAL_S`, plus the earlier `REAPER_INTERVAL_S`, `ORPHAN_SWEEP_INTERVAL_S`. Watch `/api/admin/ops` and the gauges `reconcile_open_mismatches`, `storage_tombstones_pending`, `maintenance_last_success_timestamp{job}`.
- Database writes run in a thread pool (default `min(32, cpu+4)`); size the container CPU accordingly and measure on staging.
