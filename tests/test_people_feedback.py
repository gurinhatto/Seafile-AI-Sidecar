"""People feedback: "not this person", merges, and suggestions that learn from both."""

import numpy as np
from helpers import add_media

from memories.ai import people

DIM = 512
T = 0.45  # FACE_ASSIGN_SIMILARITY


def _unit(v):
    return v / np.linalg.norm(v)


def _face(conn, uid, center, rng, noise=0.15):
    mid = add_media(conn, uid, "2024-01-01T10:00:00")
    emb = _unit(center + noise * rng.standard_normal(DIM) / np.sqrt(DIM)).astype(np.float32)
    fid = conn.execute(
        "INSERT INTO faces (media_id, user_id, x, y, w, h, det_score, embedding, model_version) VALUES (?,?,?,?,?,?,?,?,?)",
        (mid, uid, 0.1, 0.1, 0.2, 0.2, 0.9, emb.tobytes(), "v"),
    ).lastrowid
    return fid, mid, emb


def _setup(client, seafile, conn):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    rng = np.random.default_rng(1)
    ana = _unit(rng.standard_normal(DIM))
    other = _unit(rng.standard_normal(DIM))
    # A look-alike: similar enough to Ana (about 0.75) to be matched to her automatically.
    lookalike = _unit(0.75 * ana + 0.66 * other)
    return h, uid, rng, ana, lookalike


def test_not_this_person_is_remembered_and_teaches_matching(client, seafile, conn):
    h, uid, rng, ana, lookalike = _setup(client, seafile, conn)
    for _ in range(8):
        _face(conn, uid, ana, rng)
    people.recluster(conn, uid, T)
    pa = conn.execute("SELECT id FROM people").fetchone()[0]
    client.patch(f"/memories/v1/people/{pa}", json={"name": "Ana"}, headers=h)

    # Three photos of the look-alike arrive and are matched to Ana.
    look = []
    for _ in range(3):
        fid, mid, emb = _face(conn, uid, lookalike, rng)
        assert people.assign_new_face(conn, uid, fid, emb, T) == pa
        look.append((fid, mid))

    # The user marks one photo (by photo, not face) as not Ana.
    r = client.post(f"/memories/v1/people/{pa}/reject", json={"media_ids": [look[0][1]]}, headers=h).json()
    assert r["rejected"] == 1 and r["moved_to"] == {str(look[0][0]): None} and r["person"]["count"] == 10

    # Learning: a new look-alike photo is no longer given to Ana; a real Ana photo still is.
    fid, _, emb = _face(conn, uid, lookalike, rng)
    assert people.assign_new_face(conn, uid, fid, emb, T) is None
    fid2, _, emb2 = _face(conn, uid, ana, rng)
    assert people.assign_new_face(conn, uid, fid2, emb2, T) == pa

    # Nightly re-clustering: the look-alikes leave Ana and become their own (unnamed) person.
    people.recluster(conn, uid, T)
    look_ids = [f for f, _ in look] + [fid]
    owners = {r[0] for r in conn.execute(
        f"SELECT person_id FROM faces WHERE id IN ({','.join(map(str, look_ids))})")}
    assert pa not in owners and len(owners) == 1 and None not in owners
    assert conn.execute("SELECT COUNT(*) FROM faces WHERE person_id = ?", (pa,)).fetchone()[0] == 9
    assert conn.execute("SELECT name FROM people WHERE id = ?", (pa,)).fetchone()[0] == "Ana"

    # The rejected face is never offered back to Ana as a candidate.
    cands = client.get(f"/memories/v1/people/{pa}/candidates", headers=h).json()["faces"]
    assert look[0][0] not in [c["face_id"] for c in cands]


def test_rejected_face_moves_to_the_right_person_and_can_be_confirmed(client, seafile, conn):
    h, uid, rng, ana, lookalike = _setup(client, seafile, conn)
    for _ in range(5):
        _face(conn, uid, ana, rng)
    for _ in range(5):
        _face(conn, uid, lookalike, rng)
    pa = people.recluster(conn, uid, T) and conn.execute(
        "SELECT person_id FROM faces ORDER BY id LIMIT 1").fetchone()[0]
    pb = conn.execute("SELECT person_id FROM faces ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert pa != pb
    # A look-alike face wrongly in Ana's album (a manual mistake): "not Ana" sends it to B at once.
    stray, _, _ = _face(conn, uid, lookalike, rng)
    conn.execute("UPDATE faces SET person_id = ? WHERE id = ?", (pa, stray))
    r = client.delete(f"/memories/v1/people/{pa}/faces/{stray}", headers=h).json()
    assert r == {"ok": True, "moved_to": pb}

    # "Is this B?" for an unassigned face, then "yes".
    lone, mid, _ = _face(conn, uid, lookalike, rng)
    cands = client.get(f"/memories/v1/people/{pb}/candidates", headers=h).json()["faces"]
    assert cands[0]["face_id"] == lone and cands[0]["media"]["id"] == mid and cands[0]["similarity"] > 0.9
    r = client.post(f"/memories/v1/people/{pb}/faces", json={"face_ids": [lone]}, headers=h).json()
    assert r["added"] == 1
    assert conn.execute("SELECT person_id, assign_source FROM faces WHERE id = ?", (lone,)).fetchone()[:] == (pb, "manual")
    assert client.post(f"/memories/v1/people/{pb}/faces", json={"media_ids": [mid]}, headers=h).status_code == 400


def test_merge_suggestions_merge_and_different_people(client, seafile, conn):
    h, uid, rng, ana, lookalike = _setup(client, seafile, conn)
    # Ana split in two people (e.g. photos years apart), plus the look-alike.
    p1 = conn.execute("INSERT INTO people (user_id, name, created_at) VALUES (?, 'Ana', 0)", (uid,)).lastrowid
    p2 = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    p3 = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    faces = {p: [] for p in (p1, p2, p3)}
    for p, c in ((p1, ana), (p2, ana), (p3, lookalike)):
        for _ in range(4):
            fid, _, _ = _face(conn, uid, c, rng)
            conn.execute("UPDATE faces SET person_id = ? WHERE id = ?", (p, fid))
            faces[p].append(fid)

    pairs = client.get("/memories/v1/people/merge-suggestions", headers=h).json()["pairs"]
    assert [(x["a"]["id"], x["b"]["id"]) for x in pairs][0] == (p1, p2) and pairs[0]["similarity"] > 0.95
    assert len(pairs) == 3  # the look-alike is close enough to both to be asked about

    # "Different people" for the look-alike, then merge the two Anas.
    assert client.post(f"/memories/v1/people/{p3}/distinct", json={"other": p2}, headers=h).json() == {"ok": True}
    # A face once rejected for p2 that belongs to p3 stays rejected for the merged Ana.
    client.post(f"/memories/v1/people/{p2}/reject", json={"face_ids": [faces[p3][0]]}, headers=h)
    merged = client.patch(f"/memories/v1/people/{p2}", json={"merge_into": p1}, headers=h).json()
    assert merged["id"] == p1 and merged["name"] == "Ana" and merged["count"] == 8
    assert conn.execute("SELECT person_id FROM face_rejections WHERE face_id = ?", (faces[p3][0],)).fetchone()[0] == p1
    # The "different" answer carried over to the merged person: nothing left to ask.
    assert conn.execute("SELECT a, b FROM people_distinct").fetchall()[0][:] == (min(p1, p3), max(p1, p3))
    assert client.get("/memories/v1/people/merge-suggestions", headers=h).json()["pairs"] == []

    # Another user cannot touch these people.
    other = seafile.add_user("ben", "pw", "ben@example.com")
    oh = {"Authorization": f"Token {other}"}
    assert client.post(f"/memories/v1/people/{p1}/reject", json={"face_ids": faces[p1]}, headers=oh).status_code == 404
    assert client.get(f"/memories/v1/people/{p1}/candidates", headers=oh).status_code == 404
    assert client.get("/memories/v1/people/merge-suggestions", headers=oh).json()["pairs"] == []


def test_move_photos_from_one_album_to_another_person(client, seafile, conn):
    h, uid, rng, ana, lookalike = _setup(client, seafile, conn)
    for _ in range(8):
        _face(conn, uid, ana, rng)
    people.recluster(conn, uid, T)
    pa = conn.execute("SELECT id FROM people").fetchone()[0]
    look = []
    for _ in range(3):
        fid, mid, emb = _face(conn, uid, lookalike, rng)
        assert people.assign_new_face(conn, uid, fid, emb, T) == pa
        look.append((fid, mid))

    # Two look-alike photos in Ana's album are really Bea, who has no album yet: a new person.
    r = client.post(f"/memories/v1/people/{pa}/move",
                    json={"media_ids": [look[0][1]], "face_ids": [look[1][0]], "name": "Bea"}, headers=h).json()
    pb = r["to"]["id"]
    assert r["moved"] == 2 and r["to"]["name"] == "Bea" and r["to"]["count"] == 2 and r["person"]["count"] == 9
    src = {row[0]: row[1] for row in conn.execute("SELECT id, assign_source FROM faces WHERE person_id = ?", (pb,))}
    assert src == {look[0][0]: "manual", look[1][0]: "manual"}
    assert conn.execute("SELECT COUNT(*) FROM face_rejections WHERE person_id = ?", (pa,)).fetchone()[0] == 2
    assert conn.execute("SELECT 1 FROM people_distinct WHERE a = ? AND b = ?", (min(pa, pb), max(pa, pb))).fetchone()

    # The third goes to the existing Bea; clustering again leaves them where the user put them.
    r = client.post(f"/memories/v1/people/{pa}/move", json={"face_ids": [look[2][0]], "to": pb}, headers=h).json()
    assert r["moved"] == 1 and r["to"]["count"] == 3
    people.recluster(conn, uid, T)
    assert {row[0] for row in conn.execute("SELECT id FROM faces WHERE person_id = ?", (pb,))} == {f for f, _ in look}
    pairs = client.get("/memories/v1/people/merge-suggestions", headers=h).json()["pairs"]
    assert not any({p["a"]["id"], p["b"]["id"]} == {pa, pb} for p in pairs)

    # Errors: the same person, both to and name, a face that is not in this album.
    assert client.post(f"/memories/v1/people/{pa}/move", json={"face_ids": [1], "to": pa}, headers=h).status_code == 400
    assert client.post(f"/memories/v1/people/{pa}/move", json={"face_ids": [1], "to": pb, "name": "X"},
                       headers=h).status_code == 400
    assert client.post(f"/memories/v1/people/{pa}/move", json={"face_ids": [look[0][0]], "to": pb},
                       headers=h).json()["moved"] == 0
    n = conn.execute("SELECT COUNT(*) FROM people").fetchone()[0]
    r = client.post(f"/memories/v1/people/{pa}/move", json={"face_ids": [look[0][0]], "name": "Nobody"}, headers=h).json()
    assert r["moved"] == 0 and r["to"] is None and conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == n
    assert client.post(f"/memories/v1/people/{pa}/move", json={"to": 99999, "face_ids": [1]}, headers=h).status_code == 404


def test_old_person_ids_follow_merges_and_reclustering(client, seafile, conn):
    h, uid, rng, ana, lookalike = _setup(client, seafile, conn)
    pa = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    pb = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    for p in (pa, pb):
        for _ in range(3):
            fid, _, _ = _face(conn, uid, ana, rng)
            conn.execute("UPDATE faces SET person_id = ? WHERE id = ?", (p, fid))

    # Merge A into B, then the phone (still holding A) names A: B gets the name.
    assert client.patch(f"/memories/v1/people/{pa}", json={"merge_into": pb}, headers=h).json()["id"] == pb
    r = client.patch(f"/memories/v1/people/{pa}", json={"name": "Ana"}, headers=h)
    assert r.status_code == 200 and r.json()["id"] == pb and r.json()["name"] == "Ana"
    # The same merge card answered twice: no change, no error.
    r = client.patch(f"/memories/v1/people/{pa}", json={"merge_into": pb}, headers=h)
    assert r.status_code == 200 and r.json()["id"] == pb and r.json()["count"] == 6
    assert client.post(f"/memories/v1/people/{pa}/distinct", json={"other": pb}, headers=h).json() == {"ok": True}
    assert client.get(f"/memories/v1/people/{pa}/media", headers=h).status_code == 200
    assert len(client.get(f"/memories/v1/albums/person:{pa}/items", headers=h).json()["items"]) == 6
    # A merge into itself, by the same id, is still a mistake.
    assert client.patch(f"/memories/v1/people/{pb}", json={"merge_into": pb}, headers=h).status_code == 400

    # Re-clustering moves all of an unnamed person's faces to another one and deletes it.
    pc = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    pd = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    look = []
    for _ in range(6):
        fid, _, _ = _face(conn, uid, lookalike, rng)
        look.append(fid)
    conn.execute(f"UPDATE faces SET person_id = ? WHERE id IN ({','.join(map(str, look[:2]))})", (pc,))
    conn.execute(f"UPDATE faces SET person_id = ? WHERE id IN ({','.join(map(str, look[2:]))})", (pd,))
    people.recluster(conn, uid, T)
    owner = conn.execute("SELECT person_id FROM faces WHERE id = ?", (look[0],)).fetchone()[0]
    gone = pc if owner == pd else pd
    assert conn.execute("SELECT 1 FROM people WHERE id = ?", (gone,)).fetchone() is None
    r = client.patch(f"/memories/v1/people/{gone}", json={"name": "Bo"}, headers=h)
    assert r.status_code == 200 and r.json()["id"] == owner and r.json()["name"] == "Bo"

    # A new person never reuses a deleted id.
    new = people.new_person(conn, uid, None, 0)
    assert new not in (pa, pc, pd)

    # Unknown ids and other users' ids still answer 404; redirects are per user.
    assert client.patch("/memories/v1/people/99999", json={"name": "X"}, headers=h).status_code == 404
    ben = {"Authorization": f"Token {seafile.add_user('ben', 'pw', 'ben@example.com')}"}
    assert client.patch(f"/memories/v1/people/{pa}", json={"name": "X"}, headers=ben).status_code == 404

    # Redirects are forgotten after 30 days.
    conn.execute("UPDATE person_redirects SET created_at = 0")
    assert people.purge_redirects(conn) >= 2
    assert client.patch(f"/memories/v1/people/{pa}", json={"name": "X"}, headers=h).status_code == 404
