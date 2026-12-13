import numpy as np
from helpers import add_media, add_user

from memories.ai import people
from memories.ai.search import EmbeddingIndex

DIM = 512


def _unit(v):
    return v / np.linalg.norm(v)


def _add_faces(conn, u, center, n, rng, noise=0.15):
    ids = []
    for _ in range(n):
        mid = add_media(conn, u, "2024-01-01T10:00:00")
        emb = _unit(center + noise * rng.standard_normal(DIM) / np.sqrt(DIM)).astype(np.float32)
        ids.append(conn.execute(
            "INSERT INTO faces (media_id, user_id, x, y, w, h, det_score, embedding, model_version) VALUES (?,?,?,?,?,?,?,?,?)",
            (mid, u, 0.1, 0.1, 0.2, 0.2, 0.9, emb.tobytes(), "v"),
        ).lastrowid)
    return ids


def test_recluster_keeps_names_and_respects_fixes(conn):
    rng = np.random.default_rng(0)
    u = add_user(conn, "a@x")
    ca, cb = _unit(rng.standard_normal(DIM)), _unit(rng.standard_normal(DIM))
    fa = _add_faces(conn, u, ca, 8, rng)
    fb = _add_faces(conn, u, cb, 6, rng)
    stats = people.recluster(conn, u, threshold=0.45)
    assert stats["clusters"] == 2 and stats["new_people"] == 2
    pa = conn.execute("SELECT person_id FROM faces WHERE id = ?", (fa[0],)).fetchone()[0]
    assert {r[0] for r in conn.execute(f"SELECT person_id FROM faces WHERE id IN ({','.join(map(str, fa))})")} == {pa}

    people.rename(conn, u, pa, "Ana")
    people.remove_face(conn, u, pa, fa[1])
    _add_faces(conn, u, ca, 3, rng)  # more photos of Ana arrive
    people.recluster(conn, u, threshold=0.45)

    named = conn.execute("SELECT id FROM people WHERE name = 'Ana'").fetchall()
    assert [r[0] for r in named] == [pa]  # the name survives re-clustering
    assert conn.execute("SELECT COUNT(*) FROM faces WHERE person_id = ?", (pa,)).fetchone()[0] == 10
    # "Not Ana" is remembered for Ana only: the face is free for someone else, never back to her.
    assert conn.execute("SELECT person_id, removed FROM faces WHERE id = ?", (fa[1],)).fetchone()[:] == (None, 0)
    assert conn.execute("SELECT person_id FROM face_rejections WHERE face_id = ?", (fa[1],)).fetchone()[0] == pa

    pb = conn.execute("SELECT person_id FROM faces WHERE id = ?", (fb[0],)).fetchone()[0]
    people.merge(conn, u, pb, pa)
    assert conn.execute("SELECT COUNT(*) FROM people WHERE user_id = ?", (u,)).fetchone()[0] == 1


def test_new_face_joins_closest_person(conn):
    rng = np.random.default_rng(1)
    u = add_user(conn, "a@x")
    c = _unit(rng.standard_normal(DIM))
    _add_faces(conn, u, c, 5, rng)
    people.recluster(conn, u, threshold=0.45)
    pid = conn.execute("SELECT id FROM people").fetchone()[0]
    fid = _add_faces(conn, u, c, 1, rng)[0]
    emb = np.frombuffer(conn.execute("SELECT embedding FROM faces WHERE id = ?", (fid,)).fetchone()[0], dtype=np.float32)
    assert people.assign_new_face(conn, u, fid, emb, 0.45) == pid
    stranger = _unit(rng.standard_normal(DIM)).astype(np.float32)
    assert people.assign_new_face(conn, u, fid, stranger, 0.45) is None


def test_embedding_index_filters_and_ranks(conn):
    rng = np.random.default_rng(2)
    u, other = add_user(conn, "a@x"), add_user(conn, "b@x")
    vecs = {}
    for owner in (u, other):
        for _ in range(5):
            mid = add_media(conn, owner, "2024-01-01T10:00:00")
            v = _unit(rng.standard_normal(DIM)).astype(np.float16)
            vecs[mid] = (owner, v)
            conn.execute("INSERT INTO embeddings (media_id, user_id, model_version, vec) VALUES (?,?,?,?)",
                         (mid, owner, "clip-v1", v.tobytes()))
    idx = EmbeddingIndex()
    target = next(m for m, (o, _) in vecs.items() if o == u)
    hits = idx.search(conn, u, "clip-v1", vecs[target][1].astype(np.float32), None, 3)
    assert hits[0][0] == target
    assert all(vecs[m][0] == u for m, _ in hits)  # never another user's photos
    hits = idx.search(conn, u, "clip-v1", vecs[target][1].astype(np.float32), {target + 1}, 3)
    assert [m for m, _ in hits] == [target + 1]


def test_search_endpoint(client, seafile, conn, monkeypatch):
    from memories.api import routes_ai

    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    a = add_media(conn, uid, "2024-01-01T10:00:00", place="Maputo, Mozambique")
    b = add_media(conn, uid, "2023-01-01T10:00:00")
    va, vb = np.eye(DIM, dtype=np.float16)[0], np.eye(DIM, dtype=np.float16)[1]
    for mid, v in ((a, va), (b, vb)):
        conn.execute("INSERT INTO embeddings (media_id, user_id, model_version, vec) VALUES (?,?,?,?)",
                     (mid, uid, "clip-v1", v.tobytes()))

    class Stub:
        version = "clip-v1"

        def encode_text(self, texts):
            return np.eye(DIM, dtype=np.float32)[1:2]

    monkeypatch.setattr(routes_ai, "text_encoder", lambda: Stub())
    items = client.get("/memories/v1/search?q=dog", headers=h).json()["items"]
    assert [i["id"] for i in items][0] == b
    items = client.get("/memories/v1/search?q=dog&year=2024", headers=h).json()["items"]
    assert [i["id"] for i in items] == [a]
    assert client.get("/memories/v1/search?q=dog&place=Nowhere", headers=h).json()["items"] == []


def test_split_loose_clusters_separates_absorbed_small_group():
    rng = np.random.default_rng(3)
    a, b = _unit(rng.standard_normal(DIM)), _unit(rng.standard_normal(DIM))
    x = np.stack([_unit(a + 0.1 * rng.standard_normal(DIM) / np.sqrt(DIM)) for _ in range(3)]
                 + [_unit(b + 0.1 * rng.standard_normal(DIM) / np.sqrt(DIM)) for _ in range(2)]).astype(np.float32)
    labels = np.array([0, 0, 0, 0, 0])  # HDBSCAN merged both people
    out = people.split_loose_clusters(x, labels, 3)
    assert out.tolist() == [0, 0, 0, -1, -1]


def test_laion_head_loads_from_the_torch_file():
    from pathlib import Path

    from memories.ai.aesthetic import load_linear_head, normalized

    w, b = load_linear_head(Path(__file__).parent / "data" / "sa_0_4_vit_b_32_linear.pth")
    assert w.shape == (512,) and w.dtype == np.float32 and np.isfinite(w).all()
    assert isinstance(b, float)
    assert normalized(None) is None and normalized(4.0) == 0.0 and normalized(10.0) == 1.0


def test_ensure_jobs_backfills_new_stages_once(conn):
    from memories.ai.jobs import ensure_jobs
    from memories.config import Settings

    u = add_user(conn, "a@x")
    a = add_media(conn, u, "2024-01-01T10:00:00")
    add_media(conn, u, "2024-01-01T10:00:01", dup_of=a)
    add_media(conn, u, "2024-01-01T10:00:02", status="new")
    assert ensure_jobs(conn, Settings(), ["aesthetic"]) == 1
    assert ensure_jobs(conn, Settings(), ["aesthetic"]) == 0
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert (job["media_id"], job["stage"], job["priority"]) == (a, "aesthetic", 1)


def test_laion_score_drives_story_picks():
    from memories.stories.builder import Cand, score

    def cand(laion):
        return Cand(id=1, taken=None, kind="photo", lat=None, lon=None, place=None, sharpness=300.0,
                    brightness=0.5, phash=None, duration=None, aesthetic=None, face_area=0.0, vec=None, laion=laion)

    assert score(cand(7.0)) > score(cand(None)) > score(cand(4.0))
