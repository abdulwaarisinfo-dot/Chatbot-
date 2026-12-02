#!/usr/bin/env bash
# Restore drill: restore a backup into a SCRATCH database, prove it is usable, then drop it. A backup nobody has restored is not a backup.
# Never restores over the live database: the target database name must start with mosaic_drill_ and the script refuses anything else.
#   MONGODB_URI=<a disposable or staging cluster> tools/restore_drill.sh path/to/mosaic-....archive.gz [source_db_name=mosaic]
# STATUS: IMPLEMENTED, UNTESTED (no mongorestore in the authoring sandbox).
set -euo pipefail
ARCHIVE="${1:?archive path}"; SRC="${2:-mosaic}"; : "${MONGODB_URI:?}"
TARGET="mosaic_drill_$(date -u +%Y%m%d%H%M%S)"
[[ "$TARGET" == mosaic_drill_* ]] || exit 9
command -v mongorestore >/dev/null || { echo "mongorestore not found (install MongoDB Database Tools)"; exit 3; }
[ -f "$ARCHIVE.sha256" ] && (cd "$(dirname "$ARCHIVE")" && sha256sum -c "$(basename "$ARCHIVE").sha256") || echo "WARNING: no checksum file next to the archive"
START=$(date +%s)
mongorestore --uri="$MONGODB_URI" --archive="$ARCHIVE" --gzip --nsFrom="$SRC.*" --nsTo="$TARGET.*" --quiet
echo "restored into $TARGET in $(( $(date +%s) - START ))s (this is your measured restore time for this data size)"
cd "$(dirname "$0")/.."
set +e; MONGODB_DB="$TARGET" python -m app.cli check-integrity; RC=$?; set -e
python - <<PY
import os
from pymongo import MongoClient
MongoClient(os.environ["MONGODB_URI"]).drop_database("$TARGET")
PY
[ "$RC" = 0 ] && echo "DRILL PASSED: backup restores and ledger balances reconcile" || { echo "DRILL FAILED: integrity check returned $RC"; exit "$RC"; }
