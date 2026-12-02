#!/usr/bin/env bash
# Logical backup of the Mosaic database: mongodump -> one gzip archive -> optional copy to an S3-compatible bucket. STATUS: IMPLEMENTED, UNTESTED (no mongodump in the authoring sandbox).
# This is the SECOND line of defence. The first is Atlas Cloud Backup (dedicated tiers: enable snapshots AND point-in-time restore; see docs/BACKUP_AND_RECOVERY.md).
#   MONGODB_URI=... MONGODB_DB=mosaic BACKUP_DIR=/var/backups/mosaic [BACKUP_S3_URI=s3://bucket/backups/] tools/backup_mongo.sh
set -euo pipefail
: "${MONGODB_URI:?}"; DB="${MONGODB_DB:-mosaic}"; DIR="${BACKUP_DIR:-./backups}"; KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
command -v mongodump >/dev/null || { echo "mongodump not found (install MongoDB Database Tools)"; exit 3; }
mkdir -p "$DIR"; umask 077
OUT="$DIR/mosaic-$(date -u +%Y%m%dT%H%M%SZ).archive.gz"
mongodump --uri="$MONGODB_URI" --db="$DB" --archive="$OUT" --gzip --quiet
[ -s "$OUT" ] || { echo "backup is empty: refusing to report success"; rm -f "$OUT"; exit 4; }
sha256sum "$OUT" > "$OUT.sha256"
if [ -n "${BACKUP_S3_URI:-}" ]; then command -v aws >/dev/null || { echo "aws cli not found"; exit 5; }; aws s3 cp "$OUT" "$BACKUP_S3_URI" --sse AES256 --only-show-errors; aws s3 cp "$OUT.sha256" "$BACKUP_S3_URI" --only-show-errors; fi
find "$DIR" -name 'mosaic-*.archive.gz*' -mtime +"$KEEP_DAYS" -delete
echo "backup ok: $OUT ($(du -h "$OUT" | cut -f1))"
