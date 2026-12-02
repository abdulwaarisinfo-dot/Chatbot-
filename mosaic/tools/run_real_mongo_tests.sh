#!/usr/bin/env bash
# One command: install pinned dependencies into a private venv, run the safety preflight, run every real-MongoDB test, and print the verdict.
# Needs:  MONGODB_TEST_URI  and  MOSAIC_CONFIRM_DISPOSABLE_MONGODB=yes-this-database-is-disposable   (see docs/REAL_MONGODB_TESTING.md)
# Output (safe to send back for review: no credentials in any of it): docs/test_output/real_mongo_{preflight,verdict}.json, real_mongo_pytest.txt, real_mongo_junit.xml
set -euo pipefail
cd "$(dirname "$0")/.."
: "${MONGODB_TEST_URI:?set MONGODB_TEST_URI to a DISPOSABLE replica set (see docs/REAL_MONGODB_TESTING.md)}"
PY="${PYTHON:-python3}"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,13) else 1)' || { echo "Python 3.13+ required (found $("$PY" -V))"; exit 3; }
if [ ! -d .venv-mongotest ]; then "$PY" -m venv .venv-mongotest; fi
# shellcheck disable=SC1091
. .venv-mongotest/bin/activate
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements-dev.txt
mkdir -p docs/test_output
python tools/mongo_preflight.py || { echo "PREFLIGHT FAILED: nothing was run against the database."; exit 2; }
export MOSAIC_STRICT_LOOP=1
set +e
python -m pytest tests -p no:cacheprovider -q -rs --junitxml=docs/test_output/real_mongo_junit.xml -k "REAL_MONGODB or test_mongo_real" 2>&1 | tee docs/test_output/real_mongo_pytest.txt
RC=${PIPESTATUS[0]}
set -e
python tools/real_mongo_verdict.py docs/test_output/real_mongo_junit.xml
exit "$RC"
