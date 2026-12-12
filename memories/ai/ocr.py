"""Text in photos (receipts, documents, signs, screenshots) with PP-OCR on the CPU.

Models (PaddleOCR, Apache-2.0, ONNX export from huggingface.co/monkt/paddleocr-onnx):
  ocr/det.onnx   PP-OCRv3 mobile text detector (2.4 MB)
  ocr/rec.onnx   PP-OCRv5 mobile Latin-script recogniser (7.9 MB): Portuguese, English,
                 French, Spanish, Swahili and 27 more
  ocr/dict.txt   its characters, one per line

The pipeline follows PaddleOCR: a probability map finds text boxes, each box is cut out
and straightened, the recogniser reads it, CTC decoding turns it into characters.
Input is the 1024 px thumbnail, like the other AI stages.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from ..config import Settings
from .runtime import load_session

DET_MAX_SIDE = 960
DET_THRESH = 0.3          # pixel probability that counts as text
BOX_THRESH = 0.6          # mean probability inside a box to keep it
UNCLIP_RATIO = 1.5        # the detector draws boxes tighter than the text: grow them
MIN_BOX = 3
MAX_BOXES = 80            # largest boxes first; enough for a page of text
REC_HEIGHT = 48
REC_BATCH = 8
MIN_CONFIDENCE = 0.6      # drop lines the recogniser is unsure about
MEAN = np.array([0.485, 0.456, 0.406], np.float32)
STD = np.array([0.229, 0.224, 0.225], np.float32)


@dataclass
class Line:
    text: str
    confidence: float
    box: np.ndarray       # 4 x 2 points in the input image, clockwise from top-left


def _order(pts: np.ndarray) -> np.ndarray:
    """Top-left, top-right, bottom-right, bottom-left."""
    pts = pts[np.argsort(pts[:, 0])]
    left, right = pts[:2], pts[2:]
    tl, bl = left[np.argsort(left[:, 1])]
    tr, br = right[np.argsort(right[:, 1])]
    return np.array([tl, tr, br, bl], np.float32)


def _crop(img: np.ndarray, box: np.ndarray) -> np.ndarray:
    w = int(max(np.linalg.norm(box[0] - box[1]), np.linalg.norm(box[2] - box[3])))
    h = int(max(np.linalg.norm(box[0] - box[3]), np.linalg.norm(box[1] - box[2])))
    dst = np.array([[0, 0], [w, 0], [w, h], [0, h]], np.float32)
    out = cv2.warpPerspective(img, cv2.getPerspectiveTransform(box, dst), (max(w, 1), max(h, 1)),
                              borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC)
    if out.shape[0] >= out.shape[1] * 1.5:  # vertical text: turn it to read left to right
        out = np.rot90(out)
    return out


class OcrModel:
    def __init__(self, settings: Settings) -> None:
        self.det = load_session(settings.model_path(settings.ocr_det_model))
        self.rec = load_session(settings.model_path(settings.ocr_rec_model))
        dict_path = settings.model_path(settings.ocr_dict)
        self.chars: list[str] = []
        if dict_path.exists():
            # index 0 is the CTC blank; the model's last class is a space
            self.chars = [""] + dict_path.read_text(encoding="utf-8").splitlines() + [" "]

    @property
    def ready(self) -> bool:
        return self.det is not None and self.rec is not None and bool(self.chars)

    # -- detection ---------------------------------------------------------------

    def detect(self, bgr: np.ndarray) -> list[np.ndarray]:
        h, w = bgr.shape[:2]
        scale = min(1.0, DET_MAX_SIDE / max(h, w))
        nh, nw = (max(32, int(round(v * scale / 32)) * 32) for v in (h, w))
        x = (cv2.resize(bgr, (nw, nh)).astype(np.float32) / 255 - MEAN) / STD
        prob = self.det.run(None, {self.det.get_inputs()[0].name: x.transpose(2, 0, 1)[None]})[0][0, 0]
        mask = (prob > DET_THRESH).astype(np.uint8)
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        boxes = []
        for c in contours[:1000]:
            (cx, cy), (bw, bh), angle = cv2.minAreaRect(c)
            if min(bw, bh) < MIN_BOX:
                continue
            # Mean probability inside the contour, computed on its bounding box only.
            x0, y0, bw0, bh0 = cv2.boundingRect(c)
            region = np.zeros((bh0, bw0), np.uint8)
            cv2.fillPoly(region, [c.reshape(-1, 2) - [x0, y0]], 1)
            if prob[y0 : y0 + bh0, x0 : x0 + bw0][region.astype(bool)].mean() < BOX_THRESH:
                continue
            d = bw * bh * UNCLIP_RATIO / (2 * (bw + bh))
            if min(bw, bh) + 2 * d < MIN_BOX + 2:
                continue
            pts = cv2.boxPoints(((cx, cy), (bw + 2 * d, bh + 2 * d), angle))
            pts[:, 0] = np.clip(pts[:, 0] * w / nw, 0, w - 1)
            pts[:, 1] = np.clip(pts[:, 1] * h / nh, 0, h - 1)
            boxes.append(_order(pts))
        boxes.sort(key=lambda b: -cv2.contourArea(b))
        return boxes[:MAX_BOXES]

    # -- recognition ---------------------------------------------------------------

    def recognize(self, crops: list[np.ndarray]) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = [("", 0.0)] * len(crops)
        order = sorted(range(len(crops)), key=lambda i: crops[i].shape[1] / crops[i].shape[0])
        for start in range(0, len(order), REC_BATCH):
            idx = order[start : start + REC_BATCH]
            ratios = [crops[i].shape[1] / crops[i].shape[0] for i in idx]
            width = min(int(REC_HEIGHT * max(ratios + [320 / REC_HEIGHT])), 1600)
            batch = np.zeros((len(idx), 3, REC_HEIGHT, width), np.float32)
            for j, i in enumerate(idx):
                rw = min(width, max(1, math.ceil(REC_HEIGHT * ratios[j])))
                im = cv2.resize(crops[i], (rw, REC_HEIGHT)).astype(np.float32) / 255
                batch[j, :, :, :rw] = ((im - 0.5) / 0.5).transpose(2, 0, 1)
            probs = self.rec.run(None, {self.rec.get_inputs()[0].name: batch})[0]
            for j, i in enumerate(idx):
                out[i] = self._decode(probs[j])
        return out

    def _decode(self, probs: np.ndarray) -> tuple[str, float]:
        best = probs.argmax(axis=1)
        conf = probs.max(axis=1)
        keep = (best != 0) & np.concatenate([[True], best[1:] != best[:-1]])
        chars = [self.chars[k] if k < len(self.chars) else "" for k in best[keep]]
        return "".join(chars).strip(), float(conf[keep].mean()) if keep.any() else 0.0

    # -- both ----------------------------------------------------------------------

    def read(self, img: Image.Image) -> list[Line]:
        bgr = np.ascontiguousarray(np.asarray(img.convert("RGB"))[:, :, ::-1])
        boxes = self.detect(bgr)
        if not boxes:
            return []
        results = self.recognize([_crop(bgr, b) for b in boxes])
        lines = [Line(t, c, b) for (t, c), b in zip(results, boxes) if c >= MIN_CONFIDENCE and len(t) >= 2]
        # Reading order: top to bottom in rows about one line high, then left to right.
        if lines:
            height = float(np.median([np.linalg.norm(l.box[0] - l.box[3]) for l in lines])) or 1.0
            lines.sort(key=lambda l: (round(float(l.box[:, 1].mean()) / height), float(l.box[:, 0].min())))
        return lines

    def text(self, img: Image.Image) -> str:
        return "\n".join(line.text for line in self.read(img))
