# Environment variables (names only; never commit values)

| Variable | Required | Purpose |
|---|---|---|
| `APP_ENV` | prod | `production` enables Secure cookies and HSTS |
| `APP_BASE_URL` | prod | Public origin (used for CSRF origin check, reset links, sitemap) |
| `MONGODB_URI` | yes in production | MongoDB connection string (replica set required for transactions). Takes precedence over `DATABASE_PATH`; never logged. `APP_ENV=production` refuses to start without it |
| `MONGODB_DB` | no | database name (default `mosaic`) |
| `DATABASE_PATH` | dev/tests only | SQLite file path; not allowed in production |
| `UPLOAD_DIR` | yes | Private upload directory (persistent volume) |
| `OPENAI_API_KEY`, `OPENAI_MODEL_MAIN` | per provider | Both needed for the model to appear |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL_MAIN` | per provider | same |
| `GEMINI_API_KEY`, `GEMINI_MODEL_MAIN` | per provider | same |
| `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL_MAIN` | per provider | same |
| `BILLING_WEBHOOK_SECRET` | for payments | HMAC secret (32+ random chars) |
| `BILLING_PROVIDER` | for checkout | Name of a registered billing adapter. Empty means `/api/billing/checkout` returns 501. The shipped `SignedJsonProvider` only verifies webhooks |
| `REAPER_INTERVAL_S` | no (300) | Stale-reserve reaper period; 0 disables |
| `RECONCILE_INTERVAL_S` | no (900) | Financial reconciliation period (read-only: users.credits vs ledger sum); 0 disables |
| `RECONCILE_PAGE`, `RECONCILE_MAX_USERS_PER_RUN` | no (500, 5000) | Users per database read, and the most users checked per run (the cursor resumes next run) |
| `STORAGE_CLEANUP_INTERVAL_S` | no (300) | Deferred deletion of uploaded objects after file/account deletion; 0 disables |
| `ORPHAN_SWEEP_INTERVAL_S` | no (3600) | Orphan sweep period (MongoDB cascade repair); 0 disables |
| `PAYMENT_PROVIDER` | for payments | Label; billing page says payments are off while empty |
| `SMTP_URL`, `MAIL_FROM` | for reset email | `smtp://user:pass@host:587` |
| `SESSION_DAYS` | no (14) | Session lifetime |
| `MAX_PROMPT_CHARS` | no (8000) | Prompt cap |
| `MAX_OUTPUT_TOKENS` | no (1500) | Output cap per request |
| `PROVIDER_TIMEOUT_S` | no (60) | Per-read timeout; total request cap is 3x |
| `PROVIDER_MAX_ATTEMPTS` | no (3) | Max provider attempts per request (1 = no retries). Only transient errors (5xx, 429, timeout, network) before any output is streamed are retried; same request id, so never double-charged |
| `PROVIDER_RETRY_BASE_S` | no (0.4) | Exponential backoff base (with jitter) between attempts |
| `MAX_CONCURRENT_PER_USER` | no (4) | In-flight requests per user |
| `WEBHOOK_TOLERANCE_S` | no (300) | Replay window |
| `CATALOG_PATH` | no | Alternate catalog JSON |
| `FORWARDED_ALLOW_IPS` | behind proxy | uvicorn: proxy IPs trusted for `X-Forwarded-For` |

Model IDs are deliberately not hardcoded. Take them from each provider's current model documentation at deploy time.


## Added in Phase 2
| Variable | Default | Purpose |
|---|---|---|
| `REQUIRE_EMAIL_VERIFICATION` | `true` in production, `false` otherwise | Sign-up returns a neutral 202, grants no credits and no session until the emailed link is used. |
| `MAIL_FROM` | none | Required in production. |
| `SMTP_URL` | none | `smtp://user:pass@host:587` (STARTTLS). Production refuses to start without it while verification is on. |
| `TRUSTED_PROXY_HOPS` | `0` | Number of reverse proxies you operate. Rate limits read that many entries from the right of X-Forwarded-For. Set `1` behind Caddy. Wrong values let clients spoof their IP or collapse everyone into one. |
| `BLOCKED_EMAIL_DOMAINS` | none | Extra comma-separated disposable domains (a small built-in list also applies). |
| `TURNSTILE_SECRET` | none | **Backend only.** The signup page has no widget and the CSP blocks the Cloudflare script, so setting this breaks sign-up until the frontend is wired. Leave unset. |
| `MAX_USER_STORAGE_MB` / `MAX_USER_FILES` | `200` / `100` | Per-user upload caps. |
| `STORAGE_BACKEND`, `S3_*` | `local` | See docs/MIGRATION_POSTGRES_STORAGE.md. |
| `CATALOG_PATH` | `config/catalog.json` | Alternate catalog (used by tests). |
Model IDs now live in `config/catalog.json`; `OPENAI_MODEL_SOL`, `ANTHROPIC_MODEL_SONNET`, etc. optionally override an ID per deploy.

## Added 2026-12-02
| Variable | Default | Meaning |
|---|---|---|
| `OPENAI_MODEL_SOL_62` | `gpt-6.2-sol` | Optional model-id override for GPT-6.2 Sol (separate from `OPENAI_MODEL_SOL`, which is GPT-6.1 Sol) |
| `ANTHROPIC_PROMPT_CACHE` | `true` | Send `cache_control` on large, stable Claude prompts. `false` restores the pre-caching request exactly |
| `ANTHROPIC_CACHE_MIN_CHARS` | `12000` | Do not request caching below this prompt size (cache writes cost 1.25x input) |
| `DOC_PARSE_TIMEOUT_S` / `DOC_PARSE_CPU_S` / `DOC_PARSE_MEM_MB` / `DOC_PARSE_CONCURRENCY` | `30` / `20` / `1024` / `2` | Limits for the isolated document-parsing process |
Catalogue key `economics.chat_floor_fraction` (default 1.0) sets the minimum chat charge as a fraction of the model's baseline credit price.

## Added 2026-12-02
- `MFA_ENCRYPTION_KEY`: Fernet key (`python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`) encrypting admin TOTP secrets. **Required and validated at startup in production**; no fallback key. Losing it makes enrolled admins unable to sign in: back it up with the other secrets.
- `ADMIN_REQUIRE_MFA`: `true`/`1` to require MFA for admin endpoints. **Must be true when `APP_ENV=production`; the app refuses to start otherwise** (an unrecognised value is also refused). Dev default: off.
- `METRICS_TOKEN`: bearer token for the Prometheus metrics endpoint.
- `S3_SSE`: server-side encryption mode for S3 uploads.
- `SQLITE_SYNCHRONOUS`: SQLite synchronous pragma (default FULL).
- `MONGODB_URI` / `MONGODB_DB`: see the table above and docs/MONGODB_MIGRATION.md.

## Added 2026-12-03 (production-readiness phase)
**Object storage** (production refuses to boot with `STORAGE_BACKEND=local` unless `ALLOW_LOCAL_STORAGE=true` declares a persistent, backed-up volume; see docs/S3_SETUP.md)
- `STORAGE_BACKEND`: `local` (default) or `s3`. `S3_BUCKET`, `S3_REGION`, `S3_ENDPOINT` (empty for AWS S3; set for R2/B2), `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`: the bucket and its credentials. With `s3`, the first three of the bucket/key/secret trio are required at boot and `boto3` must be installed.
- `ALLOW_LOCAL_STORAGE`: `true` only if `UPLOAD_DIR` is a persistent volume you back up.

**E-mail** (docs/EMAIL_SETUP.md)
- `SMTP_URL`: `smtp://user:pass@host:587` (STARTTLS, certificates verified) or `smtps://user:pass@host:465` (implicit TLS). Percent-encode `@ : /` in credentials.
- `MAIL_FROM`: sender, e.g. `Mosaic <no-reply@mail.example.com>`; its domain must be the one you authenticated with SPF/DKIM/DMARC.

**Payments, Polar adapter** (docs/PAYMENTS.md; IMPLEMENTED and TESTED LOCALLY only)
- `BILLING_PROVIDER`: `polar` selects the adapter (default `signed-json`, Mosaic's own test contract). `BILLING_PROVIDER_USD` / `BILLING_PROVIDER_PKR` route a currency to a provider; PKR never falls back to the USD provider.
- `POLAR_SERVER`: `sandbox` (default) or `production`. `POLAR_ACCESS_TOKEN`: organization access token with `checkouts:write`. `POLAR_PRODUCT_MAP`: JSON `{"pro":"<polar product id>","ultimate":"<id>"}`.
- `BILLING_WEBHOOK_SECRET` is used by `POST /api/billing/webhook`; `BILLING_WEBHOOK_SECRET_<PROVIDER>` (e.g. `_POLAR`) by `POST /api/billing/webhook/<provider>`, so two vendors never share a secret.

**Alerting** (docs/MONITORING.md)
- `ALERT_WEBHOOK_URL`: https Slack/Discord-style incoming webhook (a malformed value stops start-up). `ALERT_WEBHOOK_FORMAT`: `slack` (default), `discord` or `json`. Test it with `python -m app.cli alert-test`.

**Google sign-in** ("Continue with Google"; OFF unless both the id and the secret are set; the secret is never logged)
- `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`: OAuth 2.0 Web client credentials from Google Cloud Console. Without both, the button is hidden and `/api/auth/google/*` return 404.
- `GOOGLE_REDIRECT_URI`: optional; defaults to `${BASE_URL}/api/auth/google/callback`. Must match an "Authorised redirect URI" of the client exactly.
