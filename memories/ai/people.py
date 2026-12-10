"""People: face clustering (HDBSCAN) and the user's manual fixes.

Rules:
- Faces the user moved or confirmed (assign_source='manual') are never changed
  by clustering.
- Faces the user removed (removed=1) are never assigned again.
- Re-clustering keeps person ids stable by matching new clusters to the
  people that already own most of their faces, so names survive.
- New faces between nightly runs join the closest person when similar enough.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter

import numpy as np

from ..db import now, transaction

log = logging.getLogger(__name__)


def _vecs(rows: list[sqlite3.Row]) -> np.ndarray:
    return np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]) if rows else np.zeros((0, 512), np.float32)


def person_centroids(conn: sqlite3.Connection, user_id: int) -> tuple[list[int], np.ndarray]:
    rows = conn.execute(
        "SELECT person_id, embedding FROM faces WHERE user_id = ? AND person_id IS NOT NULL AND removed = 0",
        (user_id,),
    ).fetchall()
    groups: dict[int, list[np.ndarray]] = {}
    for r in rows:
        groups.setdefault(r["person_id"], []).append(np.frombuffer(r["embedding"], dtype=np.float32))
    ids = list(groups)
    if not ids:
        return [], np.zeros((0, 512), np.float32)
    cents = np.stack([np.mean(groups[i], axis=0) for i in ids])
    cents /= np.maximum(np.linalg.norm(cents, axis=1, keepdims=True), 1e-12)
    return ids, cents


def assign_new_face(conn: sqlite3.Connection, user_id: int, face_id: int, emb: np.ndarray, threshold: float,
                    cache: dict | None = None) -> int | None:
    if cache is not None and "ids" in cache:
        ids, cents = cache["ids"], cache["cents"]
    else:
        ids, cents = person_centroids(conn, user_id)
        if cache is not None:
            cache.update(ids=ids, cents=cents)
    if not ids:
        return None
    sims = cents @ emb
    i = int(np.argmax(sims))
    if sims[i] >= threshold:
        conn.execute("UPDATE faces SET person_id = ? WHERE id = ?", (ids[i], face_id))
        return ids[i]
    return None


def recluster(conn: sqlite3.Connection, user_id: int, threshold: float, min_cluster_size: int = 3) -> dict:
    from sklearn.cluster import HDBSCAN

    faces = conn.execute(
        "SELECT id, embedding, person_id, assign_source FROM faces WHERE user_id = ? AND removed = 0", (user_id,)
    ).fetchall()
    auto = [f for f in faces if f["assign_source"] == "auto"]
    stats = {"faces": len(faces), "auto": len(auto), "clusters": 0, "new_people": 0}
    if len(auto) < min_cluster_size:
        return stats

    x = _vecs(auto)
    labels = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=2, metric="euclidean").fit_predict(x)
    if labels.max() < 0:
        # HDBSCAN finds no clusters when every face is the same person; allow one cluster then.
        labels = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=2, metric="euclidean",
                         allow_single_cluster=True).fit_predict(x)

    labels = split_loose_clusters(x, labels, min_cluster_size)

    # Manual faces anchor their people.
    manual_ids, manual_cents = _centroids_from(conn, user_id, [f for f in faces if f["assign_source"] == "manual"])

    clusters: dict[int, list[int]] = {}
    for idx, lab in enumerate(labels):
        if lab >= 0:
            clusters.setdefault(int(lab), []).append(idx)
    stats["clusters"] = len(clusters)

    new_assign: dict[int, int | None] = {f["id"]: None for f in auto}
    claimed: set[int] = set()
    t = now()
    with transaction(conn):
        # Biggest clusters first claim existing person ids.
        for lab, members in sorted(clusters.items(), key=lambda kv: -len(kv[1])):
            votes = Counter(auto[i]["person_id"] for i in members if auto[i]["person_id"] is not None)
            target = next((pid for pid, _ in votes.most_common() if pid not in claimed), None)
            if target is None and len(manual_ids):
                cent = x[members].mean(axis=0)
                cent /= max(np.linalg.norm(cent), 1e-12)
                sims = manual_cents @ cent
                j = int(np.argmax(sims))
                if sims[j] >= threshold:
                    target = manual_ids[j]
            if target is None:
                target = conn.execute(
                    "INSERT INTO people (user_id, created_at) VALUES (?, ?)", (user_id, t)
                ).lastrowid
                stats["new_people"] += 1
            claimed.add(target)
            for i in members:
                new_assign[auto[i]["id"]] = target

        # Noise: join the closest person if similar enough.
        noise = [i for i, lab in enumerate(labels) if lab < 0]
        if noise:
            pids, cents = _centroids_from_assign(new_assign, auto, x, manual_ids, manual_cents)
            if len(pids):
                sims = x[noise] @ cents.T
                for k, i in enumerate(noise):
                    j = int(np.argmax(sims[k]))
                    if sims[k, j] >= threshold:
                        new_assign[auto[i]["id"]] = pids[j]

        conn.executemany("UPDATE faces SET person_id = ? WHERE id = ?", [(p, fid) for fid, p in new_assign.items()])
        _cleanup_people(conn, user_id)
    return stats


SPLIT_SIMILARITY = 0.35


def split_loose_clusters(x: np.ndarray, labels: np.ndarray, min_cluster_size: int) -> np.ndarray:
    """HDBSCAN can absorb a small group of another person into a cluster.

    Inside each cluster, keep only faces linked by a chain of pairs with
    similarity >= SPLIT_SIMILARITY. Each linked group becomes its own cluster;
    groups smaller than min_cluster_size become noise.
    """
    labels = labels.copy()
    next_label = int(labels.max()) + 1
    for lab in sorted(set(labels.tolist()) - {-1}):
        idx = np.where(labels == lab)[0]
        parent = list(range(len(idx)))

        def find(a: int) -> int:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        sub = x[idx]
        for start in range(0, len(idx), 1024):  # chunked: big clusters stay within memory
            sims = sub[start:start + 1024] @ sub.T
            for i, j in zip(*np.where(sims >= SPLIT_SIMILARITY)):
                a, b = find(start + int(i)), find(int(j))
                if a != b:
                    parent[a] = b
        groups: dict[int, list[int]] = {}
        for k in range(len(idx)):
            groups.setdefault(find(k), []).append(k)
        ordered = sorted(groups.values(), key=len, reverse=True)
        for n, members in enumerate(ordered):
            if n == 0 and len(members) >= min_cluster_size:
                continue  # the main group keeps the label
            if len(members) >= min_cluster_size:
                labels[idx[members]] = next_label
                next_label += 1
            else:
                labels[idx[members]] = -1
    return labels


def _centroids_from(conn: sqlite3.Connection, user_id: int, rows: list[sqlite3.Row]) -> tuple[list[int], np.ndarray]:
    groups: dict[int, list[np.ndarray]] = {}
    for r in rows:
        if r["person_id"] is not None:
            groups.setdefault(r["person_id"], []).append(np.frombuffer(r["embedding"], dtype=np.float32))
    ids = list(groups)
    if not ids:
        return [], np.zeros((0, 512), np.float32)
    c = np.stack([np.mean(groups[i], axis=0) for i in ids])
    return ids, c / np.maximum(np.linalg.norm(c, axis=1, keepdims=True), 1e-12)


def _centroids_from_assign(assign: dict[int, int | None], auto: list[sqlite3.Row], x: np.ndarray,
                           manual_ids: list[int], manual_cents: np.ndarray) -> tuple[list[int], np.ndarray]:
    groups: dict[int, list[np.ndarray]] = {}
    for i, f in enumerate(auto):
        p = assign[f["id"]]
        if p is not None:
            groups.setdefault(p, []).append(x[i])
    ids = list(groups)
    cents = [np.mean(groups[i], axis=0) for i in ids]
    for pid, c in zip(manual_ids, manual_cents):
        if pid not in groups:
            ids.append(pid)
            cents.append(c)
    if not ids:
        return [], np.zeros((0, x.shape[1]), np.float32)
    c = np.stack(cents)
    return ids, c / np.maximum(np.linalg.norm(c, axis=1, keepdims=True), 1e-12)


def _cleanup_people(conn: sqlite3.Connection, user_id: int) -> None:
    # Unnamed people with no faces left disappear; named people stay even if empty.
    conn.execute(
        """DELETE FROM people WHERE user_id = ? AND name IS NULL
           AND id NOT IN (SELECT DISTINCT person_id FROM faces WHERE user_id = ? AND person_id IS NOT NULL)""",
        (user_id, user_id),
    )
    refresh_covers(conn, user_id)


def refresh_covers(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute(
        """UPDATE people SET cover_face_id = (
             SELECT f.id FROM faces f WHERE f.person_id = people.id AND f.removed = 0
             ORDER BY (f.w * f.h) * COALESCE(f.det_score, 0) DESC LIMIT 1)
           WHERE user_id = ?""",
        (user_id,),
    )


# -- manual edits from the app ---------------------------------------------------


def rename(conn: sqlite3.Connection, user_id: int, person_id: int, name: str | None) -> None:
    conn.execute("UPDATE people SET name = ? WHERE id = ? AND user_id = ?", (name, person_id, user_id))
    # Naming a person confirms their faces.
    conn.execute(
        "UPDATE faces SET assign_source = 'manual' WHERE person_id = ? AND user_id = ? AND removed = 0",
        (person_id, user_id),
    )


def merge(conn: sqlite3.Connection, user_id: int, source_id: int, target_id: int) -> None:
    conn.execute(
        "UPDATE faces SET person_id = ?, assign_source = 'manual' WHERE person_id = ? AND user_id = ?",
        (target_id, source_id, user_id),
    )
    src = conn.execute("SELECT name FROM people WHERE id = ? AND user_id = ?", (source_id, user_id)).fetchone()
    tgt = conn.execute("SELECT name FROM people WHERE id = ? AND user_id = ?", (target_id, user_id)).fetchone()
    if src and tgt and src["name"] and not tgt["name"]:
        conn.execute("UPDATE people SET name = ? WHERE id = ?", (src["name"], target_id))
    conn.execute("DELETE FROM people WHERE id = ? AND user_id = ?", (source_id, user_id))
    refresh_covers(conn, user_id)


def remove_face(conn: sqlite3.Connection, user_id: int, person_id: int, face_id: int) -> bool:
    cur = conn.execute(
        "UPDATE faces SET person_id = NULL, removed = 1 WHERE id = ? AND person_id = ? AND user_id = ?",
        (face_id, person_id, user_id),
    )
    refresh_covers(conn, user_id)
    return cur.rowcount > 0
