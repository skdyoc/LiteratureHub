"""Database layer: schema, provenance rules, FTS5, tags, duplicates."""
from __future__ import annotations


def test_upsert_and_set_field(db):
    pid, created = db.upsert_paper("P001")
    assert created and pid > 0
    pid2, created2 = db.upsert_paper("P001")
    assert pid2 == pid and not created2

    assert db.set_field(pid, "title", "A test title", "filename", 0.55)
    assert db.set_field(pid, "year", 2023, "filename", 0.55)
    assert db.set_field(pid, "authors", ["Alice B", "Carl D"], "markdown", 0.65)
    assert db.set_field(pid, "doi", "https://doi.org/10.1063/5.0000000", "markdown", 0.9)

    row = db.paper_row(pid)
    assert row["title"] == "A test title"
    assert row["year"] == 2023
    assert row["doi_normalized"] == "10.1063/5.0000000"


def test_provenance_manual_is_protected(db):
    pid, _ = db.upsert_paper("P001")
    db.set_field(pid, "title", "Manual title", "manual", 1.0)
    # lower-confidence sources must not overwrite manual
    assert db.set_field(pid, "title", "Crossref title", "crossref", 0.9) is False
    assert db.paper_row(pid)["title"] == "Manual title"
    prov = {p["field"]: p for p in db.provenance(pid)}
    assert prov["title"]["source"] == "manual"
    assert prov["title"]["confidence"] == 1.0


def test_higher_confidence_wins(db):
    pid, _ = db.upsert_paper("P001")
    db.set_field(pid, "title", "Local title", "filename", 0.55)
    assert db.set_field(pid, "title", "Crossref title", "crossref", 0.9)
    assert db.paper_row(pid)["title"] == "Crossref title"
    # same source, same confidence -> updates in place
    assert db.set_field(pid, "title", "Crossref title v2", "crossref", 0.9)
    assert db.paper_row(pid)["title"] == "Crossref title v2"
    # ANY lower-confidence source (even a different one) must not downgrade
    assert db.set_field(pid, "title", "Weaker other source", "openalex", 0.5) is False
    assert db.paper_row(pid)["title"] == "Crossref title v2"


def test_fts_search(db):
    pid, _ = db.upsert_paper("P001")
    db.set_field(pid, "title", "Thermal performance of catalyst", "filename", 0.55)
    db.set_field(pid, "abstract", "The catalyst operates at low temperature.", "markdown", 0.7)
    db.set_field(pid, "authors", ["Alex Rivera"], "markdown", 0.65)
    db.reindex_fts(pid, md_body="unusualmarkerword appears in the body text")
    assert pid in db.search("catalyst")
    assert pid in db.search("temperature")
    assert pid in db.search("Rivera")
    assert pid in db.search("unusualmarkerword")
    assert db.search("zzznotpresent") == []


def test_tags_and_stats(db):
    pid, _ = db.upsert_paper("P001")
    db.add_tag(pid, "catalytic")
    db.add_tag(pid, "LES")
    db.set_status(pid, pdf_status="available", md_status="available")
    s = db.stats()
    assert s["papers"] == 1 and s["with_pdf"] == 1 and s["with_md"] == 1
    assert {t["name"] for t in s["tags"]} == {"catalytic", "LES"}
    db.remove_tag(pid, "catalytic")
    assert {t["name"] for t in db.stats()["tags"]} == {"LES"}


def test_duplicate_report(db):
    import hashlib
    p1, _ = db.upsert_paper("P001")
    p2, _ = db.upsert_paper("P002")
    h = hashlib.sha256(b"x").hexdigest()
    db.upsert_file(p1, "pdf", "C:/a/paper.pdf", "paper.pdf", h, 1, "")
    db.upsert_file(p2, "pdf", "C:/b/paper.pdf", "paper.pdf", h, 1, "")
    db.set_field(p1, "doi", "10.1/x", "markdown", 0.9)
    db.set_field(p2, "doi", "10.1/x", "markdown", 0.9)
    rep = db.duplicate_report()
    assert len(rep["duplicate_files"]) == 1
    assert len(rep["duplicate_dois"]) == 1


def test_file_upsert_idempotent(db):
    pid, _ = db.upsert_paper("P001")
    from pathlib import Path
    assert db.upsert_file(pid, "pdf", Path("C:/a/paper.pdf"), "paper.pdf", "h1", 10, "t")
    assert not db.upsert_file(pid, "pdf", Path("C:/a/paper.pdf"), "paper.pdf", "h1", 10, "t")
    assert db.upsert_file(pid, "pdf", Path("C:/a/paper.pdf"), "paper.pdf", "h2", 10, "t") is False
    assert db.get_file(pid, "pdf")["sha256"] == "h2"
