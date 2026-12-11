#!/usr/bin/env bash
# Phase 3 models. Run once on the Pi:
#   ./scripts/fetch_models.sh /opt/memories/models
#
# Licences - check before you commit:
#   MobileCLIP S0 (Apple, ONNX export by Xenova): Apple's licence, shipped as LICENSE
#     in the model repo. Read it; it allows personal use and redistribution with notice.
#   InsightFace buffalo_s (SCRFD + MobileFaceNet): non-commercial research use only.
#     Fine for a private home server; replace them if you ever share the app.
#   LAION aesthetic predictor (optional, 89 MB): OpenAI CLIP ViT-B/32 image encoder (MIT,
#     int8 ONNX export by Xenova) plus LAION's linear head (MIT). Skip it with NO_AESTHETIC=1.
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

if [ "${NO_AESTHETIC:-0}" != "1" ]; then
  mkdir -p "$DEST/aesthetic"
  curl -fSL -o "$DEST/aesthetic/vision_model.onnx" \
    https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model_quantized.onnx
  curl -fSL -o "$DEST/aesthetic/sa_0_4_vit_b_32_linear.pth" \
    https://github.com/LAION-AI/aesthetic-predictor/raw/main/sa_0_4_vit_b_32_linear.pth
  echo "c7b14cead230694acc7b9447974d3cad78003c72da032e402a303b6c2429e85f  $DEST/aesthetic/sa_0_4_vit_b_32_linear.pth" | sha256sum -c -
fi
ls -la "$DEST/mobileclip_s0" "$DEST/faces" "$DEST"/aesthetic 2>/dev/null || true
echo "Models ready. Restart the worker and the API."
