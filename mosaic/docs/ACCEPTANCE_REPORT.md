# Product acceptance report, 2026-12-03

## How to read this
**Evidence levels.** *BROWSER-PROVEN, SIMULATED AI*: a real browser drove the real app, database, auth and credit accounting; the four AI vendors were a local stand-in (`tools/demo_server.py`), so this proves product behaviour and says nothing about real model answers. *UNIT/API-PROVEN*: automated tests without a browser. *NOT VERIFIED*: not run against the real thing. **Nothing in this report was tested against a real AI provider, a real MongoDB server, real e-mail, a payment provider or a hosting platform.** Raw results: `docs/acceptance/results.json`, `results-edge.json`, screenshots beside them. Re-run: `tools/run_acceptance.sh`.

## Verdict
The product works end to end as a product (sign-up to deletion, 41/41 browser checks) with simulated AI. It is demonstrable today with `python tools/demo_server.py`. It is **not yet proven with real models, real MongoDB or real payments**; those are listed under Blockers. Six user-facing defects were found by this phase and fixed (below).

## Feature-by-feature
Status: FUNCTIONAL = worked in the browser with simulated AI. PARTIAL = works with a known weakness. MOCK-ONLY = cannot work for real until an external piece exists. 

| Feature | Status | Evidence (check id: what was observed) |
|---|---|---|
| Landing page, plans, FAQ | FUNCTIONAL | A01: 3 plans, 8 model chips, no overflow. Copy reviewed against behaviour: FAQ/pricing claims on refunds and partial failure are now backed by A14, A21 |
| Registration | FUNCTIONAL | A02 weak password refused; A03 lands in app with plan free, 30 credits; A04 duplicate e-mail creates no second row |
| E-mail verification | FUNCTIONAL (link read from console; real mail NOT VERIFIED) | E01 sign-up does not sign in, login refused with "send new link"; E02 link verifies, login works; E03 link single-use |
| Login / logout / sessions | FUNCTIONAL | A05 wrong password refused; A06 /app redirects to login; E11 device 2 stays signed in after device 1 logs out, replayed old cookie is 401 |
| Password reset | FUNCTIONAL (real mail NOT VERIFIED) | A07 neutral message; E04 new password works, old 401, existing session signed out |
| Rate limiting on login | FUNCTIONAL | E12 "Too many attempts. Wait a few minutes." |
| AI chat + streaming | FUNCTIONAL with simulated AI; real streaming NOT VERIFIED | A09 244 distinct partial lengths seen while streaming; A10 vendor received 4 messages (history is sent) |
| Stop generating | FUNCTIONAL | A13 halts, partial text kept, badge "Stopped", request recorded `stopped` |
| Provider failure handling | FUNCTIONAL | A14 friendly message, no vendor detail leaked, Retry shown, balance 27 -> 27 |
| Regenerate | FUNCTIONAL | A16 |
| Model selection | FUNCTIONAL (fixed) | A08 lists 8 models with minimum prices; A15 picked DeepSeek, ledger recorded `deepseek:flash`; E09 four Pro-only models shown locked |
| Conversation history | FUNCTIONAL | A12 4 messages restored after reload; sidebar entry |
| Credits | FUNCTIONAL | A11 spent 2 = sum of request history, sidebar = API; E10 at 0 credits sending is blocked with a message and no request is created; at 1 credit a reply is delivered and balance stays >= 0 |
| Library: rename, star, archive, search, delete | FUNCTIONAL | A17 all verified, DB row gone |
| Compare (3 models), pick best, synthesise | FUNCTIONAL (fixed) | A20 3 panes, credits 518 -> 512, synthesis labelled AI-generated; A21 one vendor failing: 2 answers + error pane with Retry, charged 4 = sum of completed requests |
| Documents (Pro) | FUNCTIONAL, UX PARTIAL | A22 upload, document text reached the vendor (552 chars), fake .exe refused, delete. Attaching uses a browser `prompt()` asking for a number: works, looks crude |
| Projects (Pro) | FUNCTIONAL | A23 |
| Paid gating | FUNCTIONAL | A18 compare/docs/projects explain the plan requirement, no errors |
| Settings, privacy toggle, export | FUNCTIONAL | A24 persists across reload; A25 valid JSON, no password material |
| Account deletion | FUNCTIONAL | A26 wrong password refused; right password: 0 rows left in users, conversations, messages, usage_events, files, sessions, ledger; login 401 |
| Admin (plan, credits, users, finance panel) | FUNCTIONAL | A19 made admin via CLI, granted Pro and credits through the UI. Admin MFA is off in dev; covered by the 6-check MFA suite |
| Non-Latin text (Urdu) | FUNCTIONAL (fixed) | E05 round trip incl. reload, laid out right-to-left in bubble and sidebar |
| Security basics in the browser | FUNCTIONAL | E06 script/HTML typed into chat never runs (also 30,025-input fuzz: 0 violations); E07 double Enter = 1 request; E08 stale tab gets "Conversation not found" |
| Mobile (390 px) | FUNCTIONAL | A27 no overflow, menu opens; older suites cover compare on mobile |
| JavaScript errors | none | A28, E13 zero console/page errors |
| Billing page / Upgrade button | MOCK-ONLY | Button and return banners proven with a stand-in vendor (earlier billing suite, 6 checks); no payment provider exists, so a customer cannot pay. The page says so honestly |
| Accessibility | automated only | axe-style audit: no findings on landing, auth, legal, chat, compare, usage, docs, settings, admin (desktop + mobile). No screen-reader or real-device test |

## Defects found and fixed in this phase
1. **Pro-only models offered to free users** (they only failed after pressing Send). Now locked and labelled in the selector and compare chips; default is a usable model. `/api/models` returns `min_plan` and `available`. Test: `tests/test_pricing_ui.py`, E09.
2. **A failed model vanished from Compare** after the run (no reason, no Retry), contradicting the landing-page promise. The pane now stays with the reason and Retry. A21.
3. **Local e-mail testing was impossible**: the (correct) token redaction in the logger hid verification links, and links pointed to port 8000. Dev mails are now printed raw to the console only when `DEV_LOG_EMAILS=1` outside production; demo links use the demo's own address.
4. **Urdu/RTL text was left-aligned** (target market includes Pakistan). `dir="auto"` on messages, markdown blocks, sidebar titles and the input. The XSS fuzz allowlist accepts only that exact attribute. E05.
5. Grammar: "1 credits". 
6. Hardening: `/api/health` now reports `"database": "mongodb" | "sqlite"` and the start-up log records the engine, so the engine in use is observable rather than assumed.

## MongoDB required, no silent SQLite
UNIT/API-PROVEN (`tests/test_db_backend_guard.py`, 7 tests; mutation-checked by removing the guard, which made 2 fail):
- `APP_ENV=production` with a SQLite path refuses to start and creates no file; with nothing configured (the default is a SQLite path) it also refuses.
- If both `MONGODB_URI` and `DATABASE_PATH` are set, MongoDB wins.
- An unreachable MongoDB stops start-up; no `.db` file appears.
- The test double `fakemongo://` is not accepted unless test code registers it.
- A full user journey (sign-up, chat, history, usage, export, account deletion) on the Mongo path runs with `sqlite3.connect` and `db.sqlite_connect` booby-trapped: never called.
- Browser: the existing 25-check e2e passes on the Mongo-adapter mock and `/api/health` answers `"database":"mongodb"`.
**NOT VERIFIED:** any of this against a real MongoDB server (71 cases, `docs/REAL_MONGODB_TESTING.md`). The Mongo-path browser run uses the in-memory mock; the 41 new acceptance checks themselves ran on SQLite (they read the database file directly).

## Test totals (2026-12-03, after all changes)
pytest SQLite 627 passed / 75 skipped (71 real-Mongo cases + 4 backend-specific); pytest on the Mongo mock 608 / 94; mypy clean (29 files); ruff clean; Playwright: acceptance 28 + edge 13, plus e2e 25, compare 14, library 17, mfa 6, pricing 10, a11y 1, billing UI 6 (each re-run after the UI changes). Markdown fuzz 30,025 inputs, 0 violations.

## Known weaknesses (not fixed, ranked)
1. Document attach and conversation/project rename use browser `prompt()` dialogs: functional, unpolished.
2. A failed Compare pane disappears when you reload the page (failed requests are not stored as messages); it is only visible right after the run.
3. At zero credits the user gets a short toast, not a persistent "buy/upgrade" prompt (and cannot upgrade anyway until payments exist).
4. Chromium only. Firefox, Safari, real phones and screen readers untested.
5. Data from the demo is not representative load: one user at a time.

## Blockers (needs something outside this sandbox)
- **Real model answers and real streaming** (developer; see `docs/LIVE_PROVIDER_HANDOFF.md`).
- **Real MongoDB run** (you: Atlas test cluster + one command).
- **Payments** (paused by your instruction): customers cannot pay.
- **Real e-mail delivery**, hosting, backups (paused).
- Legal review of terms/privacy.
