"""ONNX Runtime sessions, with the Phase 5 accelerator switch.

ACCEL=cpu (default) runs everything with ONNX Runtime on the CPU.
ACCEL=npu is reserved for the vendor NPU path (Phase 5). The NPU is never a
hard dependency: if no NPU backend is installed the CPU is used and a warning
is logged once.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..config import get_settings

log = logging.getLogger(__name__)
_warned_npu = False


def load_session(path: Path):
    """Return an onnxruntime.InferenceSession, or None when the model file is missing."""
    global _warned_npu
    if not path.exists():
        log.warning("model %s not found: stage disabled", path)
        return None
    import onnxruntime as ort

    s = get_settings()
    if s.accel == "npu" and not _warned_npu:
        log.warning("ACCEL=npu requested but no NPU backend is installed; using the CPU (see Phase 5)")
        _warned_npu = True
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = s.ai_threads
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])


def input_dtype(session, index: int = 0):
    import numpy as np

    t = session.get_inputs()[index].type
    return {
        "tensor(float16)": np.float16,
        "tensor(int32)": np.int32,
        "tensor(int64)": np.int64,
    }.get(t, np.float32)
