#!/usr/bin/env bash
# Copy data/, cache/, models/ and ollama/ from this deploy folder to a fixed folder (the SSD),
# once, when switching to MEMORIES_DIR. Run as root from the deploy folder:
#   sudo ./scripts/move_storage.sh /mnt/ssd/memories
# It stops the services, copies (keeping owners and times), and deletes nothing.
set -euo pipefail
DEST="${1:?usage: sudo $0 /path/on/the/ssd}"
[ "$(id -u)" -eq 0 ] || { echo "run with sudo: the ollama folder belongs to root" >&2; exit 1; }
cd "$(dirname "$0")/.."
[ -f compose.yml ] || { echo "compose.yml not found in $(pwd)" >&2; exit 1; }
case "$DEST" in /*) ;; *) echo "give an absolute path" >&2; exit 1 ;; esac
if [ -e "$DEST/data/memories.db" ]; then
  echo "$DEST/data/memories.db already exists: not overwriting it. Move or delete it first." >&2
  exit 1
fi

docker compose --profile llm stop api worker curator llm 2>/dev/null || docker compose stop api worker
mkdir -p "$DEST"
for d in data cache models ollama; do
  if [ -d "$d" ]; then
    echo "copying $d/ ..."
    rsync -aH --info=progress2 "$d/" "$DEST/$d/"
  else
    mkdir -p "$DEST/$d"
  fi
done
chown 1000:1000 "$DEST/data" "$DEST/cache"   # the containers run as uid 1000

echo
echo "Copied to $DEST:"
du -sh "$DEST"/* 2>/dev/null || true
echo
echo "Next:"
echo "  1. In .env set: MEMORIES_DIR=$DEST"
echo "  2. docker compose --profile llm up -d    (without --profile llm if you do not run the curator)"
echo "  3. Check the app (people names, stories), then delete data/ cache/ models/ ollama/ here."
