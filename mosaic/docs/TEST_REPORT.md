> **Current counts are in `PHASE_STATUS.md` and `docs/test_output/SUMMARY.md`, derived from raw pytest output by `tools/test_summary.py`. Everything below this line is historical.**

> **HISTORICAL as of 2026-12-02 (superseded by PHASE_STATUS.md and docs/test_output/).** Test counts, flat-pricing and "caching not implemented" statements below describe earlier states.

# Test report (2026-11-16, updated after Phases 2-4 + admin finance)
Latest run: `python3 -m pytest tests -q` -> **77 passed, 10 skipped** (live). `python3 -m mypy app` -> no issues (17 files).
Per file: test_auth 12, test_ai 16, test_authz_files_billing 17, test_verification 5, test_pricing 8, test_costs_retries 15, test_finance 4 (+10 live, skipped).
Browser (Playwright, fake providers, clean server per run): `tests/e2e.js` 25 checks; `tests/e2e_compare.js` 14 checks; `tests/e2e_library.js` 17 checks (archive, unarchive, message search, JSON export, admin finance panel; desktop + mobile; zero console errors). e2e_compare's credits expectation changed 189 -> 191 because synthesis is now metered (1 credit on the test model); verified against the ledger (reserve -11, refund +2, net 9 = sum of usage_events credits).
Known test-harness limit: the e2e scripts need a freshly started `tests/e2e_server.py`; a second run reuses signed-up users and fails at signup.

## Earlier report (before Phases 2-4), kept for history
Command: `python3 -m pytest tests -q` -> **50 passed, 10 skipped**. `python3 -m mypy app` -> no issues (16 files). Playwright e2e (desktop/tablet/mobile): 25 checks + compare suite passed.
Breakdown: auth 12, AI/credits/compare 16, verification+abuse 5, authz/files/billing/archive/search/export 17.
All provider traffic in these suites is MOCKED (httpx MockTransport). The 10 skipped tests (tests/live) are real-HTTP and have NEVER run; a skip is not a pass.
Not covered: real providers, payments (only a generic signed webhook), real SMTP, PostgreSQL, S3, deployed staging, load/concurrency beyond in-process tests, real-device UI.
Journeys A-E: none verified end to end with real services.

Correction: the earlier Phase 2 report said the browser suite 'passed', but tests/e2e.js exited 1 because it counted the intentional /does-not-exist 404 as a console error. The script now ignores only that expected message; it exits 0 with 25 checks (desktop/tablet/mobile) and e2e_compare exits 0 with 14.
