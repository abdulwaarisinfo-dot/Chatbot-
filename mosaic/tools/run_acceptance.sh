#!/usr/bin/env bash
# Runs the two browser acceptance suites against fresh demo servers (SIMULATED AI vendors, SQLite files in a temp dir, nothing spent, localhost only).
# Needs: python3 with the app's requirements, node + the `playwright` npm package and a Chromium (npx playwright install chromium).
# Output: docs/acceptance/results.json, results-edge.json, screenshots. Exit code 0 only if every check passed.
set -uo pipefail
cd "$(dirname "$0")/.."
export NODE_PATH="${NODE_PATH:-$(npm root -g 2>/dev/null)}"
T=$(mktemp -d); RC=0
cleanup() { [ -n "${P1:-}" ] && kill "$P1" 2>/dev/null; [ -n "${P2:-}" ] && kill "$P2" 2>/dev/null; rm -rf "$T"; }; trap cleanup EXIT
python3 tools/demo_server.py --port 8321 --data-dir "$T/a" >"$T/a.log" 2>&1 & P1=$!
python3 tools/demo_server.py --verify --port 8322 --data-dir "$T/b" >"$T/b.log" 2>&1 & P2=$!
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8321/api/health >/dev/null 2>&1 && curl -fsS http://127.0.0.1:8322/api/health >/dev/null 2>&1 && break; sleep 0.5; done
node tests/acceptance/accept.js http://127.0.0.1:8321 "$T/a/demo.db" docs/acceptance || RC=1
node tests/acceptance/accept_edge.js http://127.0.0.1:8322 "$T/b/demo.db" "$T/b.log" docs/acceptance || RC=1
[ $RC = 0 ] && echo "ACCEPTANCE: ALL PASSED (simulated AI vendors)" || echo "ACCEPTANCE: FAILURES, see above"
exit $RC
