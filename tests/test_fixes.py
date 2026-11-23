"""Regression tests for every finding from the phase-01 review."""
from __future__ import annotations

import zipfile
from pathlib import Path

from conftest import AIP_MD, make_paper

from lithub.config import Config
from lithub.importer import finalize_mineru_result, find_paper_dirs, import_root


# ---- review finding 1: requirements must declare markdown -----------------

def test_requirements_declares_markdown():
    root = Path(__file__).resolve().parents[1]
    deps = (root / "requirements.txt").read_text(encoding="utf-8").lower()
    for needed in ("fastapi", "uvicorn", "markdown", "requests", "websocket-client"):
        assert needed in deps, f"{needed} missing from requirements.txt"


# ---- review finding 2: path mapping (F: and UNC forms) ---------------------

def test_map_path_handles_drive_unc_and_case(tmp_path: Path):
    cfg = Config.load(tmp_path)  # no local config -> defaults only
    # simulate the delivered local config via the real loader
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(
        '{"path_map": {"X:\\\\old-pc\\\\papers": "D:\\\\new-pc\\\\papers",'
        ' "\\\\\\\\192.168.1.10\\\\share\\\\papers": "D:\\\\new-pc\\\\papers"}}',
        encoding="utf-8")
    cfg = Config.load(tmp_path)
    r1 = cfg.map_path("X:\\old-pc\\papers\\P001\\paper.pdf")
    assert str(r1) == str(Path("D:\\new-pc\\papers\\P001\\paper.pdf"))
    r2 = cfg.map_path("\\\\192.168.1.10\\share\\papers\\a.pdf")
    assert str(r2).endswith("\\new-pc\\papers\\a.pdf")
    # case-insensitive + forward slashes in the key
    r3 = cfg.map_path("X:/OLD-PC/PAPERS/x.pdf")
    assert str(r3).endswith("x.pdf") and str(r3).startswith("D:")
    # unmapped path passes through untouched
    assert cfg.map_path("C:\\other\\file.txt") == Path("C:\\other\\file.txt")


def test_importer_stores_drive_letter_not_unc(db, papers_root):
    """Imported paths must keep the given form (no .resolve() to UNC)."""
    import_root(papers_root, db, enrich=False)
    row = db.list_papers()[0]
    f = db.get_file(row["id"], "pdf")
    assert str(f["path"]).lower().startswith(str(papers_root).lower())
    assert "\\\\" not in f["path"]  # no UNC double-backslash prefix


# ---- review finding 3: MinerU loop closure ----------------------------------

def _make_mineru_zip(tmp: Path) -> Path:
    zp = tmp / "fake_mineru.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("papername/full.md",
                    "# Converted Title\n\nbody text with markerword convxyz\n\n![f](images/img1.jpg)\n")
        zf.writestr("papername/images/img1.jpg", b"\xff\xd8 fakejpgdata")
    return zp


def test_finalize_mineru_result_full_loop(db, tmp_path):
    root = tmp_path / "papers"
    root.mkdir()
    make_paper(root, "2023_Test_catalyst_low_temperature", AIP_MD, with_md=False)
    import_root(root, db, enrich=False)
    paper = db.list_papers()[0]
    assert paper["md_status"] == "missing"

    managed = tmp_path / "managed-library"
    landed = finalize_mineru_result(_make_mineru_zip(tmp_path), paper["id"], db,
                                    managed, paper["folder"])
    assert Path(landed["md_path"]).is_file()
    assert landed["images"] == 1
    row = db.paper_row(paper["id"])
    assert row["md_status"] == "available"
    f = db.get_file(paper["id"], "md")
    assert f["path"] == landed["md_path"]
    imgs = [r["rel_path"] for r in db._conn.execute(
        "SELECT rel_path FROM files WHERE paper_id=? AND kind='image'", (paper["id"],))]
    assert "images/img1.jpg" in imgs  # the converted image landed and indexed
    assert "images/aaa111.jpg" in imgs  # the original scan's image still there
    assert paper["id"] in db.search("convxyz")  # FTS reindexed with new body


def test_api_convert_full_loop_with_stub_mineru(client, papers_root, tmp_path,
                                                monkeypatch):
    """The /api/convert endpoint must land full.md+images, not just a zip."""
    import lithub.connectors.mineru as mineru_mod

    class StubClient:
        def __init__(self, endpoint, token_file):
            pass

        def wait_and_download(self, pdf_path, out_dir, **kw):
            out_dir.mkdir(parents=True, exist_ok=True)
            zp = out_dir / "result.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zf.writestr("x/full.md", "# Stub Converted\n\nstub body word stubxyz\n")
            return zp

    monkeypatch.setattr(mineru_mod, "MineruClient", StubClient)
    from fastapi.testclient import TestClient  # noqa: F401
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    papers = client.get("/api/papers").json()
    pid = next(p["id"] for p in papers if p["md_status"] != "available")
    r = client.post(f"/api/convert/{pid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "converted"
    assert Path(body["md_path"]).is_file()
    d = client.get(f"/api/papers/{pid}").json()
    assert d["md_status"] == "available"
    md_file = next(f for f in d["files"] if f["kind"] == "md")
    assert md_file["path"] == body["md_path"]
    # markdown endpoint now serves the converted file
    html = client.get(f"/api/papers/{pid}/markdown").json()["html"]
    assert "Stub Converted" in html


# ---- review finding 5: unique key = (import_root, folder) -------------------

def test_same_folder_name_two_roots_are_two_papers(db, tmp_path):
    r1 = tmp_path / "rootA"
    r2 = tmp_path / "rootB"
    r1.mkdir(); r2.mkdir()
    make_paper(r1, "P001", AIP_MD)
    make_paper(r2, "P001", INLINE_OR_DIFFERENT_MD())
    import_root(r1, db, enrich=False)
    import_root(r2, db, enrich=False)
    rows = db.list_papers()
    assert len(rows) == 2  # second import must NOT overwrite the first
    assert {r["import_root"] for r in rows} == {str(r1), str(r2)}


def INLINE_OR_DIFFERENT_MD():
    from conftest import INLINE_MD
    return INLINE_MD


# ---- review finding 6: recursive discovery ----------------------------------

def test_recursive_paper_discovery(db, tmp_path):
    deep = tmp_path / "汇报" / "第三次汇报" / "文献"
    deep.mkdir(parents=True)
    make_paper(deep, "2020_Deep_paper_one", AIP_MD)
    make_paper(deep, "2021_Deep_paper_two", AIP_MD, with_pdf=False)
    dirs = find_paper_dirs(tmp_path / "汇报")
    assert len(dirs) == 2
    report = import_root(tmp_path / "汇报", db, enrich=False)
    assert len(report.papers) == 2
    keys = {p.folder for p in report.papers}
    assert "第三次汇报/文献/2020_Deep_paper_one" in keys  # rel path as key
    assert not any("images" in k for k in keys)  # no nested garbage keys


def test_paper_dir_not_descended_into(tmp_path):
    root = tmp_path / "r"
    d = root / "P001"
    (d / "images").mkdir(parents=True)
    (d / "paper.pdf").write_bytes(b"%PDF-x")
    (d / "full.md").write_text("# t\n", encoding="utf-8")
    (d / "images" / "subdir").mkdir()  # dir inside a paper folder
    (d / "images" / "subdir" / "paper.pdf").write_bytes(b"%PDF-y")  # decoy
    dirs = find_paper_dirs(root)
    assert dirs == [d]


# ---- review finding 7: elsevier search -> import ----------------------------

def test_external_search_accepts_numeric_pagination_no_key(client, monkeypatch):
    """v3 rework regression: numeric start/count must NOT yield 422.

    Hermetic: a real key may exist in workspace secrets/ on this machine, so
    its absence is simulated; the honest-501 path is then verified without
    any network call.
    """
    import lithub.connectors.elsevier as els
    from lithub.connectors.base import NotConfigured

    def _no_key(path):
        raise NotConfigured("elsevier", "(test) api key file absent")

    monkeypatch.setattr(els, "_key_from_file", _no_key)
    r = client.post("/api/search/external",
                    json={"query": "catalyst", "start": 0, "count": 10})
    assert r.status_code == 501, r.text
    assert "elsevier" in r.text.lower()
    assert "not configured" in r.text.lower()
    # jobs table records the honest attempt
    jobs = client.get("/api/jobs").json()
    assert any(j["kind"] == "search_external" and j["status"] == "not_configured"
               for j in jobs)


def test_external_search_pagination_reaches_connector(client, monkeypatch):
    """With the network call stubbed, numeric pagination must reach the
    connector verbatim and the response must carry total/start/entries."""
    import lithub.connectors.elsevier as els
    captured = {}

    def fake_search(q, key_file, start=0, count=10):
        captured.update(query=q, start=start, count=count)
        return {"total": 42, "start": start,
                "entries": [{"doi": "10.1/x", "title": "result", "journal": "J",
                             "year": "2024", "authors": [], "citedby": "1"}]}

    monkeypatch.setattr(els, "scopus_search", fake_search)
    r = client.post("/api/search/external",
                    json={"query": "catalyst", "start": 20, "count": 25})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 42 and body["start"] == 20 and len(body["entries"]) == 1
    assert captured == {"query": "catalyst", "start": 20, "count": 25}


def test_external_search_parameter_validation(client, monkeypatch):
    """Invalid parameters legitimately fail with 422 (frontend shows them
    distinctly from 501/网络错误)."""
    import lithub.connectors.elsevier as els
    from lithub.connectors.base import NotConfigured

    def _no_key(path):
        raise NotConfigured("elsevier", "(test) api key file absent")

    monkeypatch.setattr(els, "_key_from_file", _no_key)
    bad_bodies = [
        {"query": "", "start": 0, "count": 10},     # blank query
        {"query": "catalyst", "start": -1, "count": 10},  # negative start
        {"query": "catalyst", "start": 0, "count": 0},    # zero page size
        {"query": "catalyst", "start": 0, "count": 999},  # oversized page
    ]
    for b in bad_bodies:
        r = client.post("/api/search/external", json=b)
        assert r.status_code == 422, (b, r.status_code)
    # string start/count are coerced by pydantic v2 -> still accepted
    r = client.post("/api/search/external", json={"query": "catalyst",
                                                  "start": "5", "count": "10"})
    assert r.status_code == 501  # reached the connector gate (no key configured)


def test_elsevier_search_and_import(client, papers_root, monkeypatch):
    import lithub.connectors.elsevier as els

    entries = [
        {"doi": "10.9999/test.001", "title": "Scopus result one",
         "journal": "J Test", "year": "2024", "authors": ["A Author", "B Author"],
         "citedby": "7"},
        {"doi": "10.9999/test.002", "title": "Scopus result two",
         "journal": "J Test", "year": "2025", "authors": [], "citedby": "0"},
    ]
    monkeypatch.setattr(els, "scopus_search",
                        lambda q, kf, start=0, count=10: {
                            "total": 2, "start": start, "entries": entries})
    monkeypatch.setattr(els, "article_abstract",
                        lambda doi, kf: f"Abstract for {doi}")

    r = client.post("/api/search/external", json={"query": "catalyst"})
    assert r.status_code == 200 and len(r.json()["entries"]) == 2

    r = client.post("/api/import/elsevier", json={"entries": entries,
                                                  "fetch_abstract": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["imported"]) == 2 and not body["errors"]
    pid = body["imported"][0]["paper_id"]
    d = client.get(f"/api/papers/{pid}").json()
    assert d["title"] == "Scopus result one"
    assert d["year"] == 2024 and d["authors"] == ["A Author", "B Author"]
    assert d["abstract"] == "Abstract for 10.9999/test.001"
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["source"] == "elsevier" and prov["title"]["confidence"] == 0.95
    assert prov["abstract"]["source"] == "elsevier"

    # importing the same DOIs again -> skipped, not duplicated
    r2 = client.post("/api/import/elsevier", json={"entries": entries})
    assert len(r2.json()["skipped"]) == 2 and len(r2.json()["imported"]) == 0
    assert len(client.get("/api/papers").json()) == 2


def test_elsevier_import_no_doi_entry_ok(client, monkeypatch):
    r = client.post("/api/import/elsevier", json={
        "entries": [{"title": "No doi entry", "year": "2020"}],
        "fetch_abstract": False})
    assert r.status_code == 200 and len(r.json()["imported"]) == 1


# ---- review finding 8: manual clearing --------------------------------------

def test_manual_clear_doi_and_authors(client, papers_root):
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    papers = client.get("/api/papers").json()
    pid = next(p["id"] for p in papers if p["doi"])
    assert client.patch(f"/api/papers/{pid}", json={"doi": ""}).status_code == 200
    d = client.get(f"/api/papers/{pid}").json()
    assert d["doi"] is None and d["doi_normalized"] is None
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["doi"]["value"] is None and prov["doi"]["source"] == "manual"
    # automatic sources must NOT clear or refill over the manual clear
    client.patch(f"/api/papers/{pid}", json={"authors": ""})
    d = client.get(f"/api/papers/{pid}").json()
    assert d["authors"] == []
