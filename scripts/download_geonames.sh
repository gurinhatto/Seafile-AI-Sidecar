#!/usr/bin/env bash
# Phase 1 step 5: offline place names. Run once on the Pi:
#   ./scripts/download_geonames.sh /opt/memories/data/geonames
set -euo pipefail
DEST="${1:-/opt/memories/data/geonames}"
mkdir -p "$DEST"
cd "$DEST"
curl -fsSLO https://download.geonames.org/export/dump/cities1000.zip
curl -fsSLO https://download.geonames.org/export/dump/countryInfo.txt
python3 -c "import zipfile; zipfile.ZipFile('cities1000.zip').extract('cities1000.txt')"
rm cities1000.zip
wc -l cities1000.txt
echo "GeoNames ready in $DEST (restart the worker to load it)"
