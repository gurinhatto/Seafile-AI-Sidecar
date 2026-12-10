"""Face detection (SCRFD) and recognition (ArcFace / MobileFaceNet), ONNX on CPU.

Defaults match InsightFace's buffalo_s pack: det_500m.onnx (SCRFD-500M with
keypoints) and w600k_mbf.onnx (MobileFaceNet, 512-d). Check the licence: the
InsightFace model packs are for non-commercial use.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from ..config import Settings
from .clip import normalize
from .runtime import load_session

DET_SIZE = 640
NMS_IOU = 0.4

# Standard 5-point ArcFace template for a 112x112 crop.
ARCFACE_DST = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]],
    dtype=np.float32,
)


@dataclass
class Face:
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 in image pixels
    score: float
    kps: np.ndarray  # (5, 2)
    embedding: np.ndarray | None = None


def _nms(boxes: np.ndarray, scores: np.ndarray, thresh: float) -> list[int]:
    x1, y1, x2, y2 = boxes.T
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size:
        i = order[0]
        keep.append(int(i))
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
        iou = inter / (areas[i] + areas[order[1:]] - inter)
        order = order[np.where(iou <= thresh)[0] + 1]
    return keep


class FaceModel:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.version = settings.face_model_version
        self.det = load_session(settings.model_path(settings.face_det_model))
        self.rec = load_session(settings.model_path(settings.face_rec_model))
        self._lock = threading.Lock()
        self._centers: dict[tuple[int, int, int], np.ndarray] = {}
        if self.det is not None:
            n = len(self.det.get_outputs())
            self.fmc = 3 if n in (6, 9) else 5
            self.strides = [8, 16, 32] if self.fmc == 3 else [8, 16, 32, 64, 128]
            self.use_kps = n in (9, 15)
            self.num_anchors = 2 if self.fmc == 3 else 1

    @property
    def ready(self) -> bool:
        return self.det is not None and self.rec is not None and self.use_kps

    # -- detection -----------------------------------------------------------

    def detect(self, img: np.ndarray) -> list[Face]:
        """img: RGB uint8 HxWx3."""
        h, w = img.shape[:2]
        scale = DET_SIZE / max(h, w)
        nh, nw = int(round(h * scale)), int(round(w * scale))
        canvas = np.zeros((DET_SIZE, DET_SIZE, 3), dtype=np.uint8)
        canvas[:nh, :nw] = cv2.resize(img, (nw, nh))
        blob = ((canvas.astype(np.float32) - 127.5) / 128.0).transpose(2, 0, 1)[None]
        with self._lock:
            outs = self.det.run(None, {self.det.get_inputs()[0].name: blob})
        thresh = self.settings.face_det_threshold
        all_scores, all_boxes, all_kps = [], [], []
        for idx, stride in enumerate(self.strides):
            scores = outs[idx]
            boxes = outs[idx + self.fmc] * stride
            kps = outs[idx + self.fmc * 2] * stride
            if scores.ndim == 3:  # batched export
                scores, boxes, kps = scores[0], boxes[0], kps[0]
            scores = scores.reshape(-1)
            fh, fw = DET_SIZE // stride, DET_SIZE // stride
            centers = self._anchor_centers(fh, fw, stride)
            pos = np.where(scores >= thresh)[0]
            if not pos.size:
                continue
            c = centers[pos]
            b = boxes.reshape(-1, 4)[pos]
            k = kps.reshape(-1, 10)[pos]
            all_scores.append(scores[pos])
            all_boxes.append(np.stack([c[:, 0] - b[:, 0], c[:, 1] - b[:, 1], c[:, 0] + b[:, 2], c[:, 1] + b[:, 3]], axis=1))
            all_kps.append((np.repeat(c, 5, axis=0).reshape(-1, 10) + k).reshape(-1, 5, 2))
        if not all_scores:
            return []
        scores = np.concatenate(all_scores)
        boxes = np.concatenate(all_boxes) / scale
        kpss = np.concatenate(all_kps) / scale
        keep = _nms(boxes, scores, NMS_IOU)
        faces = []
        for i in keep:
            x1, y1, x2, y2 = boxes[i]
            faces.append(Face((float(max(0, x1)), float(max(0, y1)), float(min(w, x2)), float(min(h, y2))), float(scores[i]), kpss[i]))
        return faces

    def _anchor_centers(self, fh: int, fw: int, stride: int) -> np.ndarray:
        key = (fh, fw, stride)
        if key not in self._centers:
            c = np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).astype(np.float32)
            c = (c * stride).reshape(-1, 2)
            if self.num_anchors > 1:
                c = np.stack([c] * self.num_anchors, axis=1).reshape(-1, 2)
            self._centers[key] = c
        return self._centers[key]

    # -- recognition ------------------------------------------------------------

    def embed(self, img: np.ndarray, face: Face) -> np.ndarray:
        m, _ = cv2.estimateAffinePartial2D(face.kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
        if m is None:
            raise ValueError("face alignment failed")
        crop = cv2.warpAffine(img, m, (112, 112), borderValue=0.0)
        blob = ((crop.astype(np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None]
        with self._lock:
            out = self.rec.run(None, {self.rec.get_inputs()[0].name: blob})[0]
        return normalize(out[0])

    def analyze(self, image: Image.Image) -> list[Face]:
        img = np.asarray(image.convert("RGB"))
        min_size = self.settings.face_min_size
        faces = [f for f in self.detect(img) if min(f.box[2] - f.box[0], f.box[3] - f.box[1]) >= min_size]
        for f in faces:
            f.embedding = self.embed(img, f)
        return faces
