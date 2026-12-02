> **HISTORICAL as of 2026-12-02 (superseded by PHASE_STATUS.md and docs/test_output/).** Test counts, flat-pricing and "caching not implemented" statements below describe earlier states.

# Security audit — INTERNAL REVIEW, 2026-12-02
This is a self-review by the developer/assistant. **It is not an independent or external audit**, no penetration test was performed, and no dependency vulnerability scan could be run (no network for pip-audit).

## Authorization matrix (from `R(...)` declarations in app/main.py plus tests)
| Route group | Auth | Scoping | Evidence |
|---|---|---|---|
| /api/auth/* (signup, login, forgot, reset, verify, resend) | anonymous | rate-limited per IP/account | tests/test_auth.py |
| logout, DELETE /api/account | session + CSRF | own user | test_auth, test_authz_files_billing |
| conversations, projects, files, chat, compare, synthesize | session + CSRF + Origin | every query filtered by user_id | cross-user tests in test_authz_files_billing.py |
| /api/billing/webhook | HMAC signature | n/a | test_authz_files_billing.py |
| /api/admin/* and finance | session with admin flag | n/a | non-admin 403 tests |
New routes must be added to the fuzz in tests/test_hardening.py (auto-discovered by regex).

## Findings
**Critical:** none known. 
**High:** none confirmed; see Medium-1 for the closest.
**Medium**
1. ~~Document parsers run in the web process with no limits.~~ FIXED 2026-12-02: parsing runs in a separate process (app/docparse.py + app/docworker.py) with wall-clock timeout (30s), RLIMIT_CPU (20s), RLIMIT_AS (1 GiB), RLIMIT_FSIZE=0 (cannot create files), RLIMIT_NOFILE=64, scrubbed environment (no API keys), private empty cwd removed afterwards, process-group kill (grandchildren die with it), at most 2 concurrent parses, ZIP entry cap (5,000) and decompressed-size cap, output cap. 33 tests (tests/test_docparse.py) cover malformed, executable, zip-bomb, path-traversal-named, many-entry, 301-page and decompression-bomb inputs plus stand-in workers that hang, spin, hog memory, segfault, emit garbage/huge output, write files and spawn children. **Residual (Medium):** not a sandbox: same OS user, no seccomp/namespaces, RLIMIT_AS is address space not RSS, limits are Linux/POSIX only (a Windows host gets the wall-clock timeout only). Run as an unprivileged user in a container with no secrets on disk.
2. No dependency scan possible; versions are pinned in requirements.txt but unchecked against advisories.
3. Rate limits and per-user concurrency are per-process/DB-backed on one host; multiple workers or hosts weaken them.
**Low**
4. No MFA, no breached-password check, no captcha on signup.
5. Uploads not virus-scanned.
6. Behind a proxy, client IP depends on `--proxy-headers`/`FORWARDED_ALLOW_IPS` being set.
**Info / fixed this session**
7a. Anthropic prompt caching sends user content with a `cache_control` marker only; no new data leaves the app. Provider-side retention of cached prompts (5 minutes) should be mentioned in the privacy policy.
7b. Upload route now returns 503 `parser_unavailable` (not a 500) if the parser cannot start or is saturated.
7. FIXED: malformed `Content-Length`, `before=` and `days=` caused HTTP 500 (information leak risk is low, availability noise). `qint()` plus permanent tests.
8. Fuzz result: GET query fuzz (13 hostile values per parameter), 23 hostile bodies across all mutating routes (as admin and anonymous), 4 malformed Content-Length cases: no 5xx after the fix. Logout, account deletion and webhook were excluded from the body fuzz.
9. Markdown renderer: 30,025 inputs, no unescaped angle brackets or non-http(s) hrefs; self-test confirms the fuzz catches a broken renderer. Other `innerHTML` sites in static/app.js were not fuzzed.
10. CSP `default-src 'self'`; scrypt; session tokens stored hashed; API keys read from env only and never logged (test_verification.py).
11. Provider data handling is outside our control (privacy page says so; DeepSeek is China-hosted).

## Not done
External pentest, SAST, dependency scan, secrets scan of git history, WAF/DDoS, backup/restore drill.
