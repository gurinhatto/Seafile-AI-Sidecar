"""People: face clustering (HDBSCAN) and the user's manual fixes.

Rules:
- Faces the user moved or confirmed (assign_source='manual') are never changed
  by clustering.
- Faces removed with the old "not a face" flag (removed=1) are never assigned again.
- "Not this person" (face_rejections) is remembered per face and person: that face is
  never assigned to that person again, but may go to someone else. Rejected faces are
  also counter-examples: a face that looks more like the faces rejected for a person
  than like the person is not given to them (new faces, clusters and noise alike).
- "These are different people" (people_distinct) stops merge suggestions for the pair.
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


def rejected_people(conn: sqlite3.Connection, user_id: int) -> dict[int, set[int]]:
    """face id -> the people the user said this face is not."""
    out: dict[int, set[int]] = {}
    for r in conn.execute("SELECT face_id, person_id FROM face_rejections WHERE user_id = ?", (user_id,)):
        out.setdefault(r["face_id"], set()).add(r["person_id"])
    return out


def counter_examples(conn: sqlite3.Connection, user_id: int) -> dict[int, np.ndarray]:
    """person id -> embeddings of the faces rejected for them."""
    groups: dict[int, list[np.ndarray]] = {}
    for r in conn.execute(
        """SELECT r.person_id, f.embedding FROM face_rejections r JOIN faces f ON f.id = r.face_id
           WHERE r.user_id = ?""", (user_id,)):
        groups.setdefault(r["person_id"], []).append(np.frombuffer(r["embedding"], dtype=np.float32))
    return {pid: np.stack(v) for pid, v in groups.items()}


def looks_rejected(neg: dict[int, np.ndarray], person_id: int, emb: np.ndarray, sim: float) -> bool:
    """True when emb is closer to a face rejected for this person than to the person."""
    n = neg.get(person_id)
    return n is not None and float((n @ emb).max()) >= sim


def best_person(ids: list[int], sims: np.ndarray, emb: np.ndarray, threshold: float,
                neg: dict[int, np.ndarray], exclude: set[int] | frozenset = frozenset()) -> int | None:
    """The most similar person at or above the threshold that the feedback allows."""
    for i in np.argsort(-sims):
        if sims[i] < threshold:
            break
        pid = ids[int(i)]
        if pid not in exclude and not looks_rejected(neg, pid, emb, float(sims[i])):
            return pid
    return None


def assign_new_face(conn: sqlite3.Connection, user_id: int, face_id: int, emb: np.ndarray, threshold: float,
                    cache: dict | None = None, exclude: set[int] | frozenset = frozenset()) -> int | None:
    if cache is not None and "ids" in cache:
        ids, cents, neg = cache["ids"], cache["cents"], cache["neg"]
    else:
        ids, cents = person_centroids(conn, user_id)
        neg = counter_examples(conn, user_id)
        if cache is not None:
            cache.update(ids=ids, cents=cents, neg=neg)
    if not ids:
        return None
    pid = best_person(ids, cents @ emb, emb, threshold, neg, exclude)
    if pid is not None:
        conn.execute("UPDATE faces SET person_id = ? WHERE id = ?", (pid, face_id))
    return pid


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
    rejected = rejected_people(conn, user_id)
    neg = counter_examples(conn, user_id)
    prev = dict(zip(*person_centroids(conn, user_id)))  # each person before this run

    # Manual faces anchor their people.
    manual_ids, manual_cents = _centroids_from(conn, user_id, [f for f in faces if f["assign_source"] == "manual"])

    clusters: dict[int, list[int]] = {}
    for idx, lab in enumerate(labels):
        if lab >= 0:
            clusters.setdefault(int(lab), []).append(idx)
    stats["clusters"] = len(clusters)

    new_assign: dict[int, int | None] = {f["id"]: None for f in auto}
    claimed: set[int] = set()
    blocked: list[int] = []
    t = now()
    with transaction(conn):
        # Biggest clusters first claim existing person ids. A person whose feedback rejects most of
        # the cluster (a look-alike of faces the user said are not them) does not get it: the next
        # candidate does, or a new person. Faces rejected for the chosen person are placed on their own.
        for lab, members in sorted(clusters.items(), key=lambda kv: -len(kv[1])):
            cent = x[members].mean(axis=0)
            cent /= max(np.linalg.norm(cent), 1e-12)
            votes = Counter(auto[i]["person_id"] for i in members if auto[i]["person_id"] is not None)
            options = [pid for pid, _ in votes.most_common() if pid not in claimed]
            if len(manual_ids):
                sims = manual_cents @ cent
                options += [manual_ids[j] for j in np.argsort(-sims)
                            if sims[j] >= threshold and manual_ids[j] not in claimed and manual_ids[j] not in options]

            def refused(pid: int) -> list[int]:
                ref = prev.get(pid, cent)  # judge against the person as they were, not this cluster
                return [i for i in members
                        if pid in rejected.get(auto[i]["id"], ()) or looks_rejected(neg, pid, x[i], float(x[i] @ ref))]

            target, refused_here = None, []
            for pid in options:
                refused_here = refused(pid)
                if 2 * len(refused_here) <= len(members):
                    target = pid
                    break
            if target is None:
                target = new_person(conn, user_id, None, t)
                stats["new_people"] += 1
                refused_here = []
            claimed.add(target)
            blocked += refused_here
            for i in members:
                if i not in refused_here:
                    new_assign[auto[i]["id"]] = target

        # Noise and blocked faces: join the closest person the feedback allows, if similar enough.
        loose = [i for i, lab in enumerate(labels) if lab < 0] + blocked
        if loose:
            pids, cents = _centroids_from_assign(new_assign, auto, x, manual_ids, manual_cents)
            if len(pids):
                sims = x[loose] @ cents.T
                for k, i in enumerate(loose):
                    fid = auto[i]["id"]
                    new_assign[fid] = best_person(pids, sims[k], x[i], threshold, neg, rejected.get(fid, set()))

        conn.executemany("UPDATE faces SET person_id = ? WHERE id = ?", [(p, fid) for fid, p in new_assign.items()])
        # Where each old person's faces went, so their id can follow them once they are deleted.
        moved: dict[int, Counter] = {}
        for f in auto:
            old, new = f["person_id"], new_assign[f["id"]]
            if old is not None and new is not None and new != old:
                moved.setdefault(old, Counter())[new] += 1
        _cleanup_people(conn, user_id, moved)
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


def _cleanup_people(conn: sqlite3.Connection, user_id: int, moved: dict[int, Counter] | None = None) -> None:
    # Unnamed people with no faces left disappear; named people stay even if empty.
    # A deleted person's id points on to the person holding most of their former faces.
    gone = [r[0] for r in conn.execute(
        """SELECT id FROM people WHERE user_id = ? AND name IS NULL
           AND id NOT IN (SELECT DISTINCT person_id FROM faces WHERE user_id = ? AND person_id IS NOT NULL)""",
        (user_id, user_id),
    )]
    gone_set = set(gone)
    for pid in gone:
        for target, _ in (moved or {}).get(pid, Counter()).most_common():
            if target not in gone_set:
                add_redirect(conn, user_id, pid, target)
                break
    conn.executemany("DELETE FROM people WHERE id = ? AND user_id = ?", [(pid, user_id) for pid in gone])
    refresh_covers(conn, user_id)


# -- old ids of deleted people -------------------------------------------------------

REDIRECT_HOPS = 5
REDIRECT_DAYS = 30


def add_redirect(conn: sqlite3.Connection, user_id: int, old_id: int, new_id: int) -> None:
    """Person old_id is being deleted; its faces are now with new_id."""
    if old_id == new_id:
        return
    t = now()
    conn.execute(
        "INSERT OR REPLACE INTO person_redirects (user_id, old_id, new_id, created_at) VALUES (?, ?, ?, ?)",
        (user_id, old_id, new_id, t),
    )
    # Ids that pointed at old_id point at new_id now: chains stay one hop long.
    conn.execute("UPDATE person_redirects SET new_id = ? WHERE user_id = ? AND new_id = ? AND old_id != ?",
                 (new_id, user_id, old_id, new_id))
    conn.execute("DELETE FROM person_redirects WHERE user_id = ? AND old_id = new_id", (user_id,))


def new_person(conn: sqlite3.Connection, user_id: int, name: str | None, t: int) -> int:
    """A new person with an id never used before: SQLite would otherwise hand out a deleted
    person's id again, and a phone still holding that id would land on a stranger."""
    top = conn.execute(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM people), 0), COALESCE((SELECT MAX(old_id) FROM person_redirects), 0))"
    ).fetchone()[0]
    return conn.execute("INSERT INTO people (id, user_id, name, created_at) VALUES (?, ?, ?, ?)",
                        (top + 1, user_id, name, t)).lastrowid


def resolve(conn: sqlite3.Connection, user_id: int, person_id: int) -> int | None:
    """The live person behind an id the app holds: itself, or where it went after a merge
    or a re-clustering. None when the user never had such a person."""
    pid = person_id
    for _ in range(REDIRECT_HOPS + 1):
        if conn.execute("SELECT 1 FROM people WHERE id = ? AND user_id = ?", (pid, user_id)).fetchone():
            return pid
        r = conn.execute("SELECT new_id FROM person_redirects WHERE user_id = ? AND old_id = ?",
                         (user_id, pid)).fetchone()
        if r is None:
            return None
        pid = r[0]
    return None


def purge_redirects(conn: sqlite3.Connection, days: int = REDIRECT_DAYS) -> int:
    return conn.execute("DELETE FROM person_redirects WHERE created_at < ?", (now() - days * 86400,)).rowcount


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
    # The feedback moves with the faces: what was not the source is not the target either,
    # unless the merge itself brought that face in (the merge is the newer answer).
    conn.execute("UPDATE OR IGNORE face_rejections SET person_id = ? WHERE person_id = ?", (target_id, source_id))
    conn.execute(
        "DELETE FROM face_rejections WHERE person_id = ? AND face_id IN (SELECT id FROM faces WHERE person_id = ?)",
        (target_id, target_id),
    )
    for r in conn.execute("SELECT a, b FROM people_distinct WHERE a = ? OR b = ?", (source_id, source_id)).fetchall():
        other = r["b"] if r["a"] == source_id else r["a"]
        if other != target_id:
            mark_distinct(conn, user_id, other, target_id)
    src = conn.execute("SELECT name FROM people WHERE id = ? AND user_id = ?", (source_id, user_id)).fetchone()
    tgt = conn.execute("SELECT name FROM people WHERE id = ? AND user_id = ?", (target_id, user_id)).fetchone()
    if src and tgt and src["name"] and not tgt["name"]:
        conn.execute("UPDATE people SET name = ? WHERE id = ?", (src["name"], target_id))
    if conn.execute("DELETE FROM people WHERE id = ? AND user_id = ?", (source_id, user_id)).rowcount:
        add_redirect(conn, user_id, source_id, target_id)
    refresh_covers(conn, user_id)


def remove_face(conn: sqlite3.Connection, user_id: int, person_id: int, face_id: int) -> bool:
    """'This is not them' for one face (kept for older callers)."""
    return face_id in reject_faces(conn, user_id, person_id, [face_id], threshold=None)


def reject_faces(conn: sqlite3.Connection, user_id: int, person_id: int, face_ids: list[int],
                 threshold: float | None) -> dict[int, int | None]:
    """'Not this person': remember it, take the faces out, and (with a threshold) try each
    one with the next most similar person right away. Returns face id -> new person or None,
    for the faces that belong to the user."""
    out: dict[int, int | None] = {}
    t = now()
    cache: dict = {}
    for fid in dict.fromkeys(face_ids):
        f = conn.execute("SELECT id, person_id, embedding FROM faces WHERE id = ? AND user_id = ? AND removed = 0",
                         (fid, user_id)).fetchone()
        if f is None:
            continue
        conn.execute("INSERT OR IGNORE INTO face_rejections (face_id, person_id, user_id, created_at) VALUES (?, ?, ?, ?)",
                     (fid, person_id, user_id, t))
        out[fid] = f["person_id"] if f["person_id"] != person_id else None
        if f["person_id"] == person_id:
            # Back to automatic: clustering may give it to someone else, never to this person.
            conn.execute("UPDATE faces SET person_id = NULL, assign_source = 'auto' WHERE id = ?", (fid,))
            if threshold is not None:
                emb = np.frombuffer(f["embedding"], dtype=np.float32)
                exclude = {r[0] for r in conn.execute("SELECT person_id FROM face_rejections WHERE face_id = ?", (fid,))}
                cache.pop("neg", None)
                cache.pop("ids", None)  # centroids and counter-examples changed with this answer
                out[fid] = assign_new_face(conn, user_id, fid, emb, threshold, cache, exclude)
    refresh_covers(conn, user_id)
    return out


def assign_faces(conn: sqlite3.Connection, user_id: int, person_id: int, face_ids: list[int]) -> list[int]:
    """'Yes, this is them' or 'this is actually them': the faces join the person for good."""
    done = []
    for fid in dict.fromkeys(face_ids):
        cur = conn.execute(
            "UPDATE faces SET person_id = ?, assign_source = 'manual' WHERE id = ? AND user_id = ? AND removed = 0",
            (person_id, fid, user_id),
        )
        if cur.rowcount:
            conn.execute("DELETE FROM face_rejections WHERE face_id = ? AND person_id = ?", (fid, person_id))
            done.append(fid)
    refresh_covers(conn, user_id)
    return done


def move_faces(conn: sqlite3.Connection, user_id: int, person_id: int, face_ids: list[int],
               to: int | None, name: str | None = None) -> tuple[int | None, list[int]]:
    """'These are someone else': the faces leave this person for good (remembered, like a
    rejection) and join the other person for good. With no other person, a new one is made
    (named when name is given); with no faces of this person, nothing happens and nobody is made. The two are also marked as different people, so they are
    never suggested for merging. Returns (target person, moved face ids)."""
    own = [r[0] for r in conn.execute(
        f"SELECT id FROM faces WHERE person_id = ? AND user_id = ? AND removed = 0 AND id IN ({','.join('?' * len(face_ids))})",
        (person_id, user_id, *face_ids))] if face_ids else []
    if not own:
        return to, []
    if to is None:
        to = new_person(conn, user_id, name, now())
    reject_faces(conn, user_id, person_id, own, threshold=None)
    done = assign_faces(conn, user_id, to, own)
    mark_distinct(conn, user_id, person_id, to)
    return to, done


def faces_in_photos(conn: sqlite3.Connection, user_id: int, person_id: int, media_ids: list[int]) -> list[int]:
    """This person's faces in these photos (a photo can show them more than once)."""
    if not media_ids:
        return []
    marks = ",".join("?" * len(media_ids))
    return [r[0] for r in conn.execute(
        f"SELECT id FROM faces WHERE person_id = ? AND user_id = ? AND removed = 0 AND media_id IN ({marks})",
        (person_id, user_id, *media_ids))]


def mark_distinct(conn: sqlite3.Connection, user_id: int, a: int, b: int) -> None:
    a, b = min(a, b), max(a, b)
    conn.execute("INSERT OR IGNORE INTO people_distinct (user_id, a, b, created_at) VALUES (?, ?, ?, ?)",
                 (user_id, a, b, now()))


# -- suggestions that ask the user -------------------------------------------------------

MERGE_MIN_SIMILARITY = 0.35     # two people whose average faces are this close may be one
CANDIDATE_MIN_SIMILARITY = 0.30  # unassigned faces this close to a person are worth asking about


def merge_suggestions(conn: sqlite3.Connection, user_id: int, limit: int = 5) -> list[tuple[int, int, float]]:
    """Pairs of visible people that may be the same person, most similar first.
    Pairs the user called different are never suggested again."""
    ids, cents = person_centroids(conn, user_id)
    hidden = {r[0] for r in conn.execute("SELECT id FROM people WHERE user_id = ? AND hidden = 1", (user_id,))}
    keep = [k for k, pid in enumerate(ids) if pid not in hidden]
    if len(keep) < 2:
        return []
    ids = [ids[k] for k in keep]
    cents = cents[keep]
    distinct = {(r["a"], r["b"]) for r in conn.execute("SELECT a, b FROM people_distinct WHERE user_id = ?", (user_id,))}
    sims = cents @ cents.T
    pairs = []
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = min(ids[i], ids[j]), max(ids[i], ids[j])
            if sims[i, j] >= MERGE_MIN_SIMILARITY and (a, b) not in distinct:
                pairs.append((a, b, float(sims[i, j])))
    pairs.sort(key=lambda p: -p[2])
    return pairs[:limit]


def face_candidates(conn: sqlite3.Connection, user_id: int, person_id: int, limit: int = 20) -> list[tuple[int, int, float]]:
    """Faces nobody has that may be this person: (face id, media id, similarity), best first.
    Faces rejected for them, or closer to their rejected faces, are left out."""
    from ..timeline import VISIBLE

    rows = conn.execute("SELECT embedding FROM faces WHERE person_id = ? AND removed = 0", (person_id,)).fetchall()
    if not rows:
        return []
    cent = _vecs(rows).mean(axis=0)
    cent /= max(np.linalg.norm(cent), 1e-12)
    neg = counter_examples(conn, user_id)
    out = []
    for f in conn.execute(
        f"""SELECT f.id, f.media_id, f.embedding FROM faces f JOIN media m ON m.id = f.media_id
            WHERE f.user_id = ? AND f.person_id IS NULL AND f.removed = 0 AND {VISIBLE}
              AND NOT EXISTS (SELECT 1 FROM face_rejections r WHERE r.face_id = f.id AND r.person_id = ?)""",
        (user_id, person_id),
    ):
        emb = np.frombuffer(f["embedding"], dtype=np.float32)
        sim = float(emb @ cent)
        if sim >= CANDIDATE_MIN_SIMILARITY and not looks_rejected(neg, person_id, emb, sim):
            out.append((f["id"], f["media_id"], sim))
    out.sort(key=lambda c: -c[2])
    return out[:limit]
