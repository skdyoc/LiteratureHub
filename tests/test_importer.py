"""Non-destructive importer on synthetic + real pilot inputs (when present)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from lithub.importer import file_kind, import_root, sha256_of

# 真实的文献树不在仓库里;想跑这条用例就设置 LITERATUREHUB_PILOT
# 指向一个包含 paper 目录(paper.pdf/full.md/images)的根目录,否则自动 skip。
PILOT = Path(os.environ["LITERATUREHUB_PILOT"]) \
    if os.environ.get("LITERATUREHUB_PILOT") else None


def test_file_kind_classification():
    assert file_kind(Path("paper.pdf")) == "pdf"
    assert file_kind(Path("full.md")) == "md"
    assert file_kind(Path("layout.json")) == "layout"
    assert file_kind(Path("content_list.json")) == "layout"
    assert file_kind(Path("images/abc.jpg")) == "image"
    assert file_kind(Path("source_name.txt")) == "source_name"
    assert file_kind(Path("whatever.bin")) == "other"


def test_import_synthetic_root(db, papers_root):
    report = import_root(papers_root, db, enrich=False)
    assert len(report.papers) == 3
    assert not report.errors
    r0 = next(p for p in report.papers if p.folder == "2023_Test_catalyst_low_temperature")
    assert r0.created

    rows = db.list_papers(sort="title_asc")
    assert len(rows) == 3
    by_folder = {r["folder"]: r for r in rows}
    aip = by_folder["2023_Test_catalyst_low_temperature"]
    assert aip["pdf_status"] == "available" and aip["md_status"] == "available"
    pdf_only = by_folder["2021_Pdf_only_paper_no_md"]
    assert pdf_only["pdf_status"] == "available"
    assert pdf_only["md_status"] == "missing"
    assert aip["doi_normalized"] == "10.1063/5.0000000"
    assert aip["authors"][0] == "Alex Rivera"
    assert aip["journal"] == "Physics of Fluids"
    inline = by_folder["2025_Experimental_heat_transfer_exchanger"]
    assert inline["abstract"].startswith("For the largest data centers")

    # FTS body indexed -> searchable
    ids = db.search("unusualmarkerword")
    assert not ids  # marker only exists in real inputs, not synthetic
    assert db.search("catalyst")


def test_import_is_idempotent(db, papers_root):
    first = import_root(papers_root, db, enrich=False)
    second = import_root(papers_root, db, enrich=False)
    assert all(p.created for p in first.papers)
    assert all(not p.created for p in second.papers)
    assert all(p.files_new == 0 for p in second.papers)
    assert len(db.list_papers()) == 3


def test_import_records_hashes_and_paths(db, papers_root):
    import_root(papers_root, db, enrich=False)
    rows = db.list_papers()
    pid = rows[0]["id"]
    f = db.get_file(pid, "pdf")
    real = papers_root / rows[0]["folder"] / "paper.pdf"
    assert f["sha256"] == sha256_of(real)
    assert f["sha256"] == hashlib.sha256(real.read_bytes()).hexdigest()
    assert Path(f["path"]) == real.resolve() or Path(f["path"]) == real


def test_import_never_modifies_inputs(db, papers_root):
    def snapshot(root: Path):
        return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime,
                                           sha256_of(p) if p.is_file() else "")
                for p in sorted(root.rglob("*")) if p.is_file()}
    before = snapshot(papers_root)
    import_root(papers_root, db, enrich=False)
    import_root(papers_root, db, enrich=False)
    assert snapshot(papers_root) == before


def test_import_real_pilot_if_available(db):
    """Runs against the real 5-paper pilot set when the mapped drive is present."""
    if PILOT is None or not PILOT.is_dir():
        import pytest
        pytest.skip(f"pilot inputs not available: {PILOT}")
    report = import_root(PILOT, db, enrich=False)
    assert len(report.papers) == 5, [p.folder for p in report.papers]
    assert not report.errors
    for p in report.papers:
        assert p.files_seen >= 4  # pdf + md + layout + source_name (+images)
    rows = db.list_papers()
    assert all(r["pdf_status"] == "available" for r in rows)
    assert all(r["md_status"] == "available" for r in rows)
    assert all(r["year"] for r in rows)      # every paper got a year
    assert all(r["title"] for r in rows)     # every paper got a title
    dois = [r["doi_normalized"] for r in rows if r["doi_normalized"]]
    assert len(dois) >= 2  # doi regex works on the real markdown
