# Test summary (derived by tools/test_summary.py from the raw pytest output next to this file)

## sqlite: 476 passed, 0 failed, 86 skipped, 0 errors (exit 0)

- 71 skipped: real MongoDB (MONGODB_TEST_URI unset)
- 10 skipped: live provider (LIVE_TESTS / keys unset)
- 4 skipped: SQLite/PostgreSQL-specific or FK-enforced backend only
- 1 skipped: ANTHROPIC_API_KEY not set (a skip is not a pass)

## fakemongo: 460 passed, 0 failed, 102 skipped, 0 errors (exit 0)

- 71 skipped: real MongoDB (MONGODB_TEST_URI unset)
- 20 skipped: SQLite/PostgreSQL-specific or FK-enforced backend only
- 10 skipped: live provider (LIVE_TESTS / keys unset)
- 1 skipped: ANTHROPIC_API_KEY not set (a skip is not a pass)
