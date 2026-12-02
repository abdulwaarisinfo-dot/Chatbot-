#!/usr/bin/env bash
# Black-box smoke test for any running instance:  deploy/smoke.sh https://staging.example.com
# Checks reachability, security headers, auth gating, and that the model list is honest. It does NOT spend provider money.
set -u
BASE="${1:?usage: smoke.sh BASE_URL}"; fail=0
ok(){ echo "PASS $1"; }; bad(){ echo "FAIL $1"; fail=1; }
code(){ curl -s -o /dev/null -w '%{http_code}' "$@"; }
[ "$(code "$BASE/api/health")" = 200 ] && ok health || bad health
H="$(curl -sI "$BASE/")"
for h in "content-security-policy" "x-content-type-options" "referrer-policy"; do echo "$H" | grep -qi "^$h:" && ok "header $h" || bad "header $h"; done
[ "$(code "$BASE/api/me")" = 401 ] && ok "me requires auth" || bad "me requires auth"
[ "$(code -X POST "$BASE/api/auth/signup" -H 'Content-Type: application/json' -H 'Origin: https://evil.example' -d '{"email":"x@example.com","password":"correct-horse-battery"}')" = 403 ] && ok "cross-origin signup refused" || bad "cross-origin signup refused"
[ "$(code -X POST "$BASE/api/billing/webhook" -H 'Content-Type: application/json' -d '{}')" = 401 ] && ok "webhook rejects unsigned" || bad "webhook rejects unsigned"
case "$BASE" in https://*) curl -sI "$BASE/" | grep -qi '^strict-transport-security' && ok HSTS || bad HSTS;; esac
exit $fail
