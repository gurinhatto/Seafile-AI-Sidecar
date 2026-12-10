#!/usr/bin/env bash
# Phase 3 models. Run once on the Pi:
#   ./scripts/fetch_models.sh /opt/memories/models
#
# Licences - check before you commit:
#   MobileCLIP S0 (Apple, ONNX export by Xenova): Apple's licence, shipped as LICENSE
#     in the model repo. Read it; it allows personal use and redistribution with notice.
#   InsightFace buffalo_s (SCRFD + MobileFaceNet): non-commercial research use only.
#     Fine for a private home server; replace them if you ever share the app.
set -euo pipefail
DEST="${1:-/opt/memories/models}"
mkdir -p "$DEST/mobileclip_s0" "$DEST/faces"

HF=https://huggingface.co/Xenova/mobileclip_s0/resolve/main
for f in onnx/vision_model.onnx onnx/text_model.onnx tokenizer.json preprocessor_config.json; do
  curl -fSL -o "$DEST/mobileclip_s0/$(basename "$f")" "$HF/$f"
done

TMP="$(mktemp -d)"
curl -fSL -o "$TMP/buffalo_s.zip" https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip
python3 - "$TMP/buffalo_s.zip" "$DEST/faces" <<'PY'
import sys, zipfile, shutil, os
z = zipfile.ZipFile(sys.argv[1])
for name in z.namelist():
    if name.endswith(("det_500m.onnx", "w600k_mbf.onnx")):
        with z.open(name) as src, open(os.path.join(sys.argv[2], os.path.basename(name)), "wb") as dst:
            shutil.copyfileobj(src, dst)
PY
rm -rf "$TMP"
ls -la "$DEST/mobileclip_s0" "$DEST/faces"
echo "Models ready. Restart the worker and the API."
