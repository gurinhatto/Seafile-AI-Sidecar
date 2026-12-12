"""Text inside documents for /files/search."""

import io
import zipfile

import pytest
from conftest import FakeFile

from memories import doctext

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
T = 'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'


def _zip(members: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, xml in members.items():
            z.writestr(name, xml)
    return buf.getvalue()


def docx(text: str) -> bytes:
    return _zip({"word/document.xml": f'<w:document {W}><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p>'
                                      f'<w:p><w:r><w:t>second</w:t></w:r><w:r><w:t> paragraph</w:t></w:r></w:p></w:body></w:document>'})


def pptx(text: str) -> bytes:
    return _zip({"ppt/slides/slide2.xml": f"<p:sld {A} xmlns:p='p'><a:p><a:r><a:t>later slide</a:t></a:r></a:p></p:sld>",
                 "ppt/slides/slide1.xml": f"<p:sld {A} xmlns:p='p'><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>"})


def xlsx(text: str) -> bytes:
    return _zip({"xl/sharedStrings.xml": f"<sst {S}><si><t>{text}</t></si></sst>",
                 "xl/worksheets/sheet1.xml": f"<worksheet {S}><sheetData><row><c><v>4250</v></c></row></sheetData></worksheet>"})


def odt(text: str) -> bytes:
    return _zip({"content.xml": f"<office:document-content {T} xmlns:office='o'><text:h>Title</text:h>"
                                f"<text:p>{text}</text:p></office:document-content>"})


def pdf(text: str) -> bytes:
    """A one-page PDF with a text line (hand-written, with a correct xref table)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


@pytest.mark.parametrize("ext,make", [("docx", docx), ("pptx", pptx), ("xlsx", xlsx), ("odt", odt), ("pdf", pdf)])
def test_extract_formats(tmp_path, ext, make):
    p = tmp_path / f"f.{ext}"
    p.write_bytes(make("Invoice Mahotas 2024"))
    text = doctext.extract(p, ext)
    assert "Invoice Mahotas 2024" in text
    if ext == "docx":
        assert "second paragraph" in text
    if ext == "pptx":
        assert text.index("Invoice") < text.index("later slide")  # slide order, not zip order
    if ext == "xlsx":
        assert "4250" in text


def test_extract_text_rtf_and_broken(tmp_path):
    (tmp_path / "a.txt").write_bytes("Café list\r\n\tmilk".encode("utf-8-sig"))
    assert doctext.extract(tmp_path / "a.txt", "txt") == "Café list milk"
    (tmp_path / "b.txt").write_bytes("naïve".encode("latin-1"))
    assert doctext.extract(tmp_path / "b.txt", "txt") == "naïve"
    (tmp_path / "c.rtf").write_bytes(rb"{\rtf1\ansi{\fonttbl\f0 Arial;}\f0\pard Hello \b world\b0 caf\'e9\par}")
    text = doctext.extract(tmp_path / "c.rtf", "rtf")
    assert "Hello" in text and "world" in text and "café" in text and "rtf1" not in text
    (tmp_path / "d.docx").write_bytes(b"not a zip")
    with pytest.raises(zipfile.BadZipFile):
        doctext.extract(tmp_path / "d.docx", "docx")


def _login(client, seafile, user, email):
    token = seafile.add_user(user, "pw", email)
    assert client.post("/memories/v1/auth/login", json={"username": user, "password": "pw"}).status_code == 200
    return {"Authorization": f"Token {token}"}


def test_worker_reads_documents_and_search_finds_them(client, seafile, conn):
    from memories.worker import Worker

    h = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Docs")
    seafile.files[("r1", "/work/q3.docx")] = FakeFile(docx("Quarterly budget for Inhambane"), 300)
    seafile.files[("r1", "/scan.pdf")] = FakeFile(pdf("Electricity bill EDM"), 200)
    seafile.files[("r1", "/broken.xlsx")] = FakeFile(b"garbage", 100)
    seafile.files[("r1", "/old.doc")] = FakeFile(b"\xd0\xcf\x11\xe0", 50)  # legacy format: never read
    seafile.files[("r1", "/budget notes.txt")] = FakeFile(b"nothing here", 10)
    hb = _login(client, seafile, "ben", "ben@example.com")
    w = Worker()
    assert w.crawl_if_due()
    while w.doc_text_step():
        pass
    status = dict(conn.execute("SELECT f.name, t.status FROM file_text t JOIN files f ON f.id = t.file_id"))
    assert status == {"q3.docx": "done", "scan.pdf": "done", "broken.xlsx": "error", "budget notes.txt": "done"}

    res = client.get("/memories/v1/files/search?q=budget", headers=h).json()["items"]
    # The name match comes first, then the document that contains the word, with a snippet.
    assert [f["name"] for f in res] == ["budget notes.txt", "q3.docx"]
    assert "snippet" not in res[0] and "Quarterly budget" in res[1]["snippet"]
    assert [f["name"] for f in client.get("/memories/v1/files/search?q=electr", headers=h).json()["items"]] == ["scan.pdf"]
    assert client.get('/memories/v1/files/search?q=" OR *', headers=h).status_code == 200  # never FTS syntax
    assert client.get("/memories/v1/files/search?q=budget", headers=hb).json()["items"] == []  # other user

    # An edited document is read again; a deleted one leaves the index.
    seafile.files[("r1", "/work/q3.docx")] = FakeFile(docx("Annual plan"), 400)
    del seafile.files[("r1", "/scan.pdf")]
    seafile.set_head("r1", "c2")
    conn.execute("DELETE FROM kv WHERE key = 'last_crawl'")
    assert w.crawl_if_due()
    while w.doc_text_step():
        pass
    names = lambda q: [f["name"] for f in client.get(f"/memories/v1/files/search?q={q}", headers=h).json()["items"]]
    assert names("annual") == ["q3.docx"] and names("quarterly") == [] and names("electricity") == []
    assert conn.execute("SELECT COUNT(*) FROM file_fts").fetchone()[0] == 2
    # Broken files are retried a few times at most, then left alone.
    conn.execute("UPDATE file_text SET attempts = 3 WHERE status = 'error'")
    assert not w.doc_text_step()
