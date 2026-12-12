"""Text in photos: CTC decoding, the job stage, search and media details."""

import os
import unicodedata
from pathlib import Path

import numpy as np
import pytest
from helpers import add_media

from memories.ai import ocr


def _model(chars):
    m = ocr.OcrModel.__new__(ocr.OcrModel)
    m.chars = [""] + list(chars) + [" "]
    return m


def test_ctc_decoding_collapses_repeats_and_blanks():
    m = _model("abc")
    # frames: a a _ a b b _ c (space) c  ->  "aab c c" ... check by hand: a,a collapse; blank splits a; b,b collapse
    seq = [1, 1, 0, 1, 2, 2, 0, 3, 4, 3]
    probs = np.full((len(seq), 5), 0.01, np.float32)
    for t, k in enumerate(seq):
        probs[t, k] = 0.96
    text, conf = m._decode(probs)
    assert text == "aabc c" and conf == pytest.approx(0.96)
    assert m._decode(np.eye(5, dtype=np.float32)[[0, 0, 0]]) == ("", 0.0)


def test_box_points_are_ordered_clockwise_from_top_left():
    pts = np.array([[10, 50], [100, 50], [100, 10], [10, 10]], np.float32)
    assert ocr._order(pts).tolist() == [[10, 10], [100, 10], [100, 50], [10, 50]]


class _StubOcr:
    def __init__(self, texts):
        self.texts = texts

    def text(self, img):
        return self.texts.pop(0)


def test_ocr_stage_search_and_details(client, seafile, conn, env):
    from PIL import Image

    from memories.ai import jobs
    from memories.config import get_settings
    from memories.indexer.process import enqueue_ai_jobs
    from memories.indexer.thumbs import thumb_path

    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    settings = get_settings()
    receipt = add_media(conn, uid, "2024-03-15T10:00:00", thumb_key="aa/receipt")
    beach = add_media(conn, uid, "2024-03-16T10:00:00", thumb_key="aa/beach")
    for mid, key in ((receipt, "aa/receipt"), (beach, "aa/beach")):
        p = thumb_path(settings.thumbs_dir, key, 1024)
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64)).save(p)
        enqueue_ai_jobs(conn, mid, None, settings)

    models = jobs.AIModels(settings)
    models._loaded = True
    models._ocr = _StubOcr(["Electricidade de Moçambique\nTotal a pagar: 1.250,00 MT", ""])
    assert models.enabled_stages() == ["ocr"]
    while jobs.run_one(conn, models, allow_backfill=True):
        pass
    done = conn.execute("SELECT media_id, status FROM jobs WHERE stage = 'ocr'").fetchall()
    assert {r["media_id"]: r["status"] for r in done} == {receipt: "done", beach: "done"}

    detail = client.get(f"/memories/v1/media/{receipt}", headers=h).json()
    assert detail["text"].startswith("Electricidade de Moçambique")
    assert client.get(f"/memories/v1/media/{beach}", headers=h).json()["text"] is None

    # Accents do not matter, words are prefixes, and every word must be in the photo.
    for q in ("mocambique", "electricidade total", "Moçamb"):
        res = client.get("/memories/v1/search", params={"q": q}, headers=h).json()
        assert [m["id"] for m in res["items"]][:1] == [receipt], q
    assert client.get("/memories/v1/search", params={"q": "electricidade beach"}, headers=h).json()["items"] == []
    assert client.get("/memories/v1/search", params={"q": '"*'}, headers=h).status_code == 200

    # Another user never finds it; deleting the photo removes its text.
    other = seafile.add_user("ben", "pw", "ben@example.com")
    assert client.get("/memories/v1/search", params={"q": "mocambique"},
                      headers={"Authorization": f"Token {other}"}).json()["items"] == []
    conn.execute("DELETE FROM jobs WHERE media_id = ?", (receipt,))
    conn.execute("DELETE FROM media WHERE id = ?", (receipt,))
    assert conn.execute("SELECT COUNT(*) FROM media_fts").fetchone()[0] == 0


MODELS = os.environ.get("MEMORIES_TEST_MODELS")


@pytest.mark.skipif(not MODELS or not (Path(MODELS) / "ocr" / "rec.onnx").exists(),
                    reason="set MEMORIES_TEST_MODELS to a models folder with ocr/ to run")
def test_real_models_read_a_receipt(monkeypatch):
    from PIL import Image, ImageDraw, ImageFont

    from memories.config import Settings

    monkeypatch.setenv("MODELS_DIR", MODELS)
    m = ocr.OcrModel(Settings())
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    font = ImageFont.truetype(font_path, 28) if Path(font_path).exists() else ImageFont.load_default(28)
    img = Image.new("RGB", (1024, 600), (245, 240, 230))
    d = ImageDraw.Draw(img)
    lines = ["Electricidade de Moçambique", "Total a pagar: 1.250,00 MT", "Obrigado pela preferência"]
    for i, t in enumerate(lines):
        d.text((60, 80 + i * 100), t, font=font, fill=(20, 20, 20))
    # Compared the way search compares (accents ignored): small accent slips do not matter.
    plain = lambda t: "".join(c for c in unicodedata.normalize("NFD", t) if not unicodedata.combining(c)).lower()
    assert [plain(t) for t in m.text(img.rotate(3, fillcolor=(245, 240, 230))).splitlines()] == [plain(t) for t in lines]
    assert m.text(Image.new("RGB", (800, 600), (90, 140, 200))) == ""
