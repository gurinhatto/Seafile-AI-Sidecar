#!/usr/bin/env bash
# Phase 6 daily backup (the worker also does this nightly). Cron example:
#   30 3 * * * /opt/memories/scripts/backup.sh /opt/memories/data/memories.db /mnt/backup/memories
set -euo pipefail
DB="${1:-/opt/memories/data/memories.db}"
DEST="${2:-/backup}"
KEEP_DAYS="${KEEP_DAYS:-14}"
mkdir -p "$DEST"
OUT="$DEST/memories-$(date +%F).db"
sqlite3 "$DB" ".backup '$OUT'"
sqlite3 "$OUT" "PRAGMA integrity_check;" | grep -qx ok
find "$DEST" -name 'memories-*.db' -mtime +"$KEEP_DAYS" -delete
echo "backup ok: $OUT"
