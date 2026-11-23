"""MinerU client input rules (2026-09-18 batch: 4 of 11 papers failed on
exactly these three, all reported by the service as one opaque message).

1. >100-char file names lost their `.pdf` to a blind slice -> "-60002
   unsupported file type" (#218, #250)
2. a truncated local pdf was uploaded anyway -> "parsing failed, please try
   again later", which no retry can fix (#203, #302)
3. documents past the 200-page ceiling were rejected outright (#268, 594p)
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from lithub.connectors.base import PdfIncomplete, RemoteError
from lithub.connectors.mineru import MineruClient, upload_name

GOOD = (b"%PDF-1.4\n" + b"page body\n" * 200 + b"startxref\n12\n%%EOF\n")
STUB = (b"%PDF-1.4\n" + b"page body\n" * 200 +
        b"startxref\n0\n%%EOF\n" + b"more objects\n" * 200)


def _client(tmp_path: Path) -> MineruClient:
    tok = tmp_path / "mineru_token.txt"
    tok.write_text("test-token\n", encoding="utf-8")
    return MineruClient("https://mineru.example/api/v4", tok)


def _pdf(tmp_path: Path, name: str, body: bytes = GOOD) -> Path:
    p = tmp_path / name
    p.write_bytes(body)
    return p


# ------------------------------------------------------- 1. uploaded name

def test_upload_name_keeps_the_pdf_suffix():
    long_name = "Towards Smart Sensors for Building System Automation_" \
                "Different Node Layouts and Duty-Cycles Limits.pdf"   # 102 chars
    assert len(long_name) == 102
    out = upload_name(Path(long_name))
    assert len(out) <= 100
    assert out.endswith(".pdf")
    assert out.startswith("Towards Smart Sensors")


def test_upload_name_leaves_short_names_alone():
    assert upload_name(Path("short title.pdf")) == "short title.pdf"


def test_upload_name_survives_a_title_that_is_only_suffix():
    assert upload_name(Path("x" * 300 + ".pdf")).endswith(".pdf")


def test_submit_sends_a_name_the_service_accepts(tmp_path, monkeypatch):
    """The multipart payload must carry the shortened, still-pdf name."""
    long_pdf = _pdf(tmp_path, "A" * 98 + ".pdf")
    seen = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self):
            return {"code": 0, "data": {"batch_id": "b1",
                                        "file_urls": ["https://up/x"]}}

    class PutResp:
        def raise_for_status(self): pass

    class Sess:
        def post(self, url, headers=None, json=None, timeout=None):
            seen["name"] = json["files"][0]["name"]
            return Resp()

        def put(self, url, data=None, timeout=None):
            return PutResp()

    # the client builds its own proxy-free Session (see _sess) - stub that
    monkeypatch.setattr("lithub.connectors.mineru._sess", lambda: Sess())
    out = _client(tmp_path).submit(long_pdf)
    assert out["batch_id"] == "b1"
    assert seen["name"].endswith(".pdf") and len(seen["name"]) <= 100


# --------------------------------------------------- 2. truncated local pdf

def test_submit_refuses_a_truncated_pdf_before_any_upload(tmp_path, monkeypatch):
    def explode(*a, **k):
        raise AssertionError("no network call may happen for a broken pdf")
    monkeypatch.setattr("lithub.connectors.mineru._sess", explode)
    stub = _pdf(tmp_path, "cut-off.pdf", STUB)
    with pytest.raises(PdfIncomplete) as e:
        _client(tmp_path).submit(stub)
    assert "re-download" in str(e.value)


def test_submit_accepts_a_complete_pdf(tmp_path, monkeypatch):
    class Resp:
        def raise_for_status(self): pass
        def json(self):
            return {"code": 0, "data": {"batch_id": "b", "file_urls": ["u"]}}
    class Sess:
        def post(self, *a, **k):
            return Resp()

        def put(self, *a, **k):
            return type("R", (), {"raise_for_status": lambda s: None})()

    monkeypatch.setattr("lithub.connectors.mineru._sess", lambda: Sess())
    assert _client(tmp_path).submit(_pdf(tmp_path, "ok.pdf"))["batch_id"] == "b"


def test_not_configured_still_wins_over_the_integrity_check(tmp_path):
    """A missing token must say so - the file was never even looked at."""
    from lithub.connectors.base import NotConfigured
    c = MineruClient("https://mineru.example/api/v4", tmp_path / "absent.txt")
    with pytest.raises(NotConfigured):
        c.submit(_pdf(tmp_path, "ok.pdf"))


# ------------------------------------------------- 3. >200-page documents

pymupdf = pytest.importorskip("pymupdf")
PAGE_LIMIT = 200


def _paged(tmp_path: Path, pages: int, name: str = "big.pdf") -> Path:
    doc = pymupdf.open()
    try:
        for i in range(pages):
            p = doc.new_page()
            p.insert_text((72, 72), f"page {i + 1}")
        dst = tmp_path / name
        doc.save(dst)
    finally:
        doc.close()
    return dst


def test_no_split_below_the_ceiling(tmp_path):
    c = _client(tmp_path)
    assert c._split_plan(_paged(tmp_path, 5), tmp_path) == []


def test_split_plan_covers_every_page_once(tmp_path):
    c = _client(tmp_path)
    parts = c._split_plan(_paged(tmp_path, 594), tmp_path)
    assert [(f, l) for _p, f, l in parts] == [(1, 200), (201, 400), (401, 594)]
    for part_pdf, first, last in parts:
        assert part_pdf.is_file()
        with pymupdf.open(part_pdf) as d:
            assert d.page_count == last - first + 1


def test_parts_are_merged_into_one_mineru_shaped_zip(tmp_path, monkeypatch):
    """Merged output must look like a normal MinerU zip (full.md + images/),
    with per-part image names so two parts cannot collide, references
    rewritten to match, and the scratch part pdfs cleaned up."""
    c = _client(tmp_path)
    out = tmp_path / "zips"
    out.mkdir()
    parts = []
    for i in (1, 2):
        p = tmp_path / f"big-p{i}.pdf"
        p.write_bytes(b"%PDF-1.4 part")
        parts.append((p, (i - 1) * 200 + 1, i * 200))

    def fake_convert(part_pdf, out_dir, timeout_s, interval):
        idx = part_pdf.stem.rsplit("p", 1)[-1]
        z = out_dir / f"{part_pdf.stem}_mineru.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("full.md", f"# part {idx}\n\n![](images/fig.jpg)\n")
            zf.writestr("images/fig.jpg", b"\xff\xd8part" + idx.encode())
        return z

    monkeypatch.setattr(c, "_convert_to_zip", fake_convert)
    monkeypatch.setattr(c, "_split_plan", lambda pdf, o, t=None: parts)
    merged = c.wait_and_download(tmp_path / "big.pdf", out)

    with zipfile.ZipFile(merged) as zf:
        names = sorted(zf.namelist())
        assert names == ["full.md", "images/p1-fig.jpg", "images/p2-fig.jpg"]
        text = zf.read("full.md").decode("utf-8")
    assert text.count("images/fig.jpg") == 0          # every ref namespaced
    assert "images/p1-fig.jpg" in text and "images/p2-fig.jpg" in text
    assert "# part 1" in text and "# part 2" in text
    assert "part 2/2" in text                          # provenance comment
    assert not any(p.is_file() for p, _f, _l in parts), "scratch pdfs removed"
    assert not list(out.glob("*-parts-*")), "staging dir removed"


def test_single_document_skips_the_merge_path(tmp_path, monkeypatch):
    """No split -> the plain one-upload path, byte for byte."""
    c = _client(tmp_path)
    c._split_plan = lambda pdf, o, t=None: []
    z = tmp_path / "z.zip"
    z.write_bytes(b"zip")
    monkeypatch.setattr(c, "_convert_to_zip", lambda *a, **k: z)
    assert c.wait_and_download(_pdf(tmp_path, "small.pdf"), tmp_path) == z


def test_page_limit_error_tells_the_user_to_install_pymupdf(tmp_path, monkeypatch):
    """When the service rejects on page count and we cannot count locally,
    the message must say how to fix it instead of just 'failed'."""
    c = _client(tmp_path)
    c.submit = lambda pdf: {"batch_id": "b"}          # no upload, no network
    monkeypatch.setattr(c, "poll", lambda batch: {
        "state": "failed", "zip_url": None,
        "err_msg": "number of pages exceeds limit (200 pages)",
        "extracted_pages": None, "total_pages": None})
    monkeypatch.setattr("lithub.connectors.mineru.page_count", lambda p: None)
    with pytest.raises(RemoteError) as e:
        c.wait_and_download(_pdf(tmp_path, "huge.pdf"), tmp_path, timeout_s=1)
    assert "pymupdf" in str(e.value)


# ------------------------------------- composite volumes (book chapters)

CHAPTER = "Test Research Progress of Batch Sizing at High Demand Rates"


def _book(tmp_path: Path, pages: int, name: str = "book.pdf",
          toc: list | None = None) -> Path:
    """A multi-section pdf with a real outline, like a proceedings volume."""
    doc = pymupdf.open()
    try:
        for i in range(pages):
            doc.new_page().insert_text((72, 72), f"page {i + 1}")
        doc.set_toc(toc if toc is not None else [
            [1, "Front Matter", 1],
            [1, CHAPTER + " for High Volume Warehouses", 5],
            [2, "1 Introduction", 5],
            [1, "Strength Analysis and Test of Aircraft Engine Room Rods", 12],
        ])
        dst = tmp_path / name
        doc.save(dst)
    finally:
        doc.close()
    return dst


def test_composite_volume_is_narrowed_to_its_chapter(tmp_path):
    """Paper #268 is chapter 35 of a 594-page proceedings. Converting the
    whole book wastes the page quota and buries the chapter - the pdf's own
    outline names the chapter, so that range wins."""
    from lithub.connectors.mineru import section_pages
    book = _book(tmp_path, 40)
    assert section_pages(book, CHAPTER + " for High Volume Warehouses") == (5, 11)
    # last section runs to the end of the document
    last = "Strength Analysis and Test of Aircraft Engine Room Rods"
    assert section_pages(book, last) == (12, 40)


def test_section_lookup_refuses_a_guess(tmp_path):
    """Only an exact (normalized) outline hit may narrow the range: a wrong
    guess would convert the wrong text, which is worse than too much."""
    from lithub.connectors.mineru import section_pages
    book = _book(tmp_path, 40)
    assert section_pages(book, "A totally different title") is None
    assert section_pages(book, "Slowed") is None            # too short
    assert section_pages(book, "Test Research Progress of") is None  # prefix
    assert section_pages(book, "") is None
    plain = _paged(tmp_path, 3, "nooutline.pdf")            # no outline at all
    assert section_pages(plain, CHAPTER) is None


def test_split_plan_uses_the_chapter_range(tmp_path):
    """>200 pages, but the title's own section is 7 pages -> ONE small part,
    not three 200-page uploads."""
    c = _client(tmp_path)
    book = _book(tmp_path, 594)
    parts = c._split_plan(book, tmp_path, CHAPTER + " for High Volume Warehouses")
    assert [(f, l) for _p, f, l in parts] == [(5, 11)]
    with pymupdf.open(parts[0][0]) as d:
        assert d.page_count == 7


def test_split_plan_chunks_a_section_that_is_still_too_long(tmp_path):
    """A section past the ceiling is chunked within its own range."""
    c = _client(tmp_path)
    book = _book(tmp_path, 594, "book2.pdf", toc=[
        [1, "Huge Review Chapter", 10],
        [2, "1 Part One", 10],
        [1, "Next Chapter", 500],
    ])
    parts = c._split_plan(book, tmp_path, "Huge Review Chapter")
    assert [(f, l) for _p, f, l in parts] == [(10, 209), (210, 409), (410, 499)]


def test_page_count_reports_none_without_pymupdf(monkeypatch):
    """Split support is optional: no PyMuPDF -> no local count, no crash."""
    import builtins
    real_import = builtins.__import__

    def no_pymupdf(name, *a, **k):
        if name == "pymupdf":
            raise ImportError("not installed")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_pymupdf)
    from lithub.connectors.mineru import page_count
    assert page_count(Path("whatever.pdf")) is None


def test_mineru_session_ignores_env_proxy(monkeypatch):
    """The shell that starts the service can carry HTTP_PROXY=127.0.0.1:7890
    (Clash). MinerU is domestic and answered WinError 10054 on 2026-11-09
    when four convert jobs were pushed through that exit, so every request in
    this client must ignore the environment."""
    from lithub.connectors import mineru
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    s = mineru._sess()
    assert s.trust_env is False
    assert not s.proxies
