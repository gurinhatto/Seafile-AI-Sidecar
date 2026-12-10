"""Semantic search: one float16 embedding per photo, brute-force cosine with numpy.

For 100,000 photos the matrix is about 100 MB as float16 and a query takes a
fraction of a second. Each user's matrix is cached in memory and reloaded when
their embeddings change.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass

import numpy as np


@dataclass
class _UserIndex:
    stamp: tuple
    ids: np.ndarray
    mat: np.ndarray  # float16 (N, D)


class EmbeddingIndex:
    def __init__(self) -> None:
        self._cache: dict[tuple[int, str], _UserIndex] = {}
        self._lock = threading.Lock()

    def _load(self, conn: sqlite3.Connection, user_id: int, version: str) -> _UserIndex:
        stamp = tuple(conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(rowid), 0) FROM embeddings WHERE user_id = ? AND model_version = ?",
            (user_id, version),
        ).fetchone())
        key = (user_id, version)
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit.stamp == stamp:
                return hit
        rows = conn.execute(
            "SELECT media_id, vec FROM embeddings WHERE user_id = ? AND model_version = ? ORDER BY media_id",
            (user_id, version),
        ).fetchall()
        if rows:
            ids = np.array([r["media_id"] for r in rows], dtype=np.int64)
            mat = np.stack([np.frombuffer(r["vec"], dtype=np.float16) for r in rows])
        else:
            ids = np.zeros(0, dtype=np.int64)
            mat = np.zeros((0, 1), dtype=np.float16)
        idx = _UserIndex(stamp, ids, mat)
        with self._lock:
            self._cache[key] = idx
        return idx

    def search(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        version: str,
        query: np.ndarray,
        allowed: set[int] | None,
        limit: int,
    ) -> list[tuple[int, float]]:
        idx = self._load(conn, user_id, version)
        if not len(idx.ids):
            return []
        sims = idx.mat.astype(np.float32) @ query.astype(np.float32)
        if allowed is not None:
            mask = np.isin(idx.ids, np.fromiter(allowed, dtype=np.int64, count=len(allowed)))
            sims = np.where(mask, sims, -np.inf)
        k = min(limit, len(sims))
        top = np.argpartition(-sims, k - 1)[:k]
        top = top[np.argsort(-sims[top])]
        return [(int(idx.ids[i]), float(sims[i])) for i in top if np.isfinite(sims[i])]


shared_index = EmbeddingIndex()


def similar_pairs(vecs: np.ndarray, threshold: float = 0.95) -> list[tuple[int, int]]:
    sims = vecs @ vecs.T
    i, j = np.where(np.triu(sims, 1) > threshold)
    return list(zip(i.tolist(), j.tolist()))
