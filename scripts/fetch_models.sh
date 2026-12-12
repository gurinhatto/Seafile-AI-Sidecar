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
#   PP-OCR (optional, 10 MB): PaddleOCR text detector and Latin-script recogniser (Apache-2.0,
#     ONNX export by monkt), for text in photos. Skip it with NO_OCR=1.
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
if [ "${NO_OCR:-0}" != "1" ]; then
  mkdir -p "$DEST/ocr"
  OCR=https://huggingface.co/monkt/paddleocr-onnx/resolve/7b02d0a30a07ba2b92ad1ff5a8941ae2c633de65
  curl -fSL -o "$DEST/ocr/det.onnx" "$OCR/detection/v3/det.onnx"
  curl -fSL -o "$DEST/ocr/rec.onnx" "$OCR/languages/latin/rec.onnx"
  curl -fSL -o "$DEST/ocr/dict.txt" "$OCR/languages/latin/dict.txt"
  sha256sum -c - <<SUMS
ee40e80071ba3a320d4efda75f3e22047a7d049e9bf7bcaaf9daea23fc21b935  $DEST/ocr/det.onnx
614ffc2d6d3902d360fad7f1b0dd455ee45e877069d14c4e51a99dc4ef144409  $DEST/ocr/rec.onnx
3c0a8a79b612653c25f765271714f71281e4e955962c153e272b7b8c1d2b13ff  $DEST/ocr/dict.txt
SUMS
fi
ls -la "$DEST/mobileclip_s0" "$DEST/faces" "$DEST"/aesthetic "$DEST"/ocr 2>/dev/null || true
echo "Models ready. Restart the worker and the API."
