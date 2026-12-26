"""Domain services (papers/assets/merge/library/settings/importing) shared by
legacy /api routes, /api/v1 routes and the CLI (2.0-b1).  Temp databases only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from lithub.config import Config
from lithub.services import assets as assets_service
from lithub.services import importing as importing_service
from lithub.services import library as library_service
from lithub.services import merge as merge_service
from lithub.services import papers as papers_service
from lithub.services import settings as settings_service


def _cfg(tmp_path: Path) -> Config:
    return Config.load(tmp_path, write_local=False)


def _paper(db, folder: str = "p1", **fields) -> int:
    pid, _ = db.upsert_paper(folder, import_root="test")
    for k, v in fields.items():
        db.set_field(pid, k, v, "manual", 1.0)
    db.reindex_metadata(pid)
    return pid


def test_short_substring_uses_literal_text_and_filtered_snippets(db):
    pid = _paper(db, "a", title="离岸试验", year=2021)
    _paper(db, "b", title="风机测试", year=2022)
    db.reindex_fts(pid, "x" * 200 + "海上风机尾流 A% B_ " + "y" * 200)
    for term in ("风机", "尾", "a%", "B_"):
        hits = papers_service.search(db, query=term, mode="substring", year=2021)
        assert [r["id"] for r in hits] == [pid]
        snippet = hits[0]["snippet"]
        assert term.lower() in snippet.lower() and len(snippet) < 120
    assert db.search_substring("尾流") == [pid]
    assert db.search_substring("") == []
    assert db.search_substring("_%") == []


def test_search_by_doi_does_not_require_full_text(db):
    pid = _paper(db, "bare", title="No full text", doi="10.1234/AbC-10.2", year=2024)
    for mode in ("word", "substring"):
        for term in ("10.1234/abc-10.2", "doi: 10.1234/ABC-10.2",
                     "https://doi.org/10.1234/ABC-10.2"):
            hits = papers_service.search(db, query=term, mode=mode)
            assert [r["id"] for r in hits] == [pid]
            assert "10.1234/abc-10.2" in hits[0]["snippet"].lower()
            assert not papers_service.search(db, query=term, mode=mode, year=2000)


def test_papers_service_search_detail_edit_tags_delete_cite(tmp_path, db):
    cfg = _cfg(tmp_path)
    pid = _paper(db, "papers/a", title="Catalyst paper", year=2023)
    pid2 = _paper(db, "papers/b", title="Other work", year=2021)
    rows = papers_service.search(db, query="catalyst")
    assert [r["id"] for r in rows] == [pid]
    assert papers_service.search(db, query="catalyst", year=2021) == []
    assert papers_service.search(db, year=2023)[0]["id"] == pid
    assert papers_service.stats(db)["papers"] == 2

    detail = papers_service.get_paper(cfg, db, pid)
    assert detail["id"] == pid and detail["title"] == "Catalyst paper"
    assert detail["authors"] == [] and detail["tags"] == []
    with pytest.raises(papers_service.PaperNotFound):
        papers_service.get_paper(cfg, db, 99999)

    res = papers_service.edit_paper(db, pid, {"title": "Edited", "year": "1999",
                                              "keywords": "a, b", "unknown": 1})
    assert res["changed"] == {"title": "Edited", "year": 1999, "keywords": ["a", "b"]}
    d = papers_service.get_paper(cfg, db, pid)
    assert d["title"] == "Edited" and d["year"] == 1999 and d["keywords"] == ["a", "b"]
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["source"] == "manual" and prov["title"]["confidence"] == 1.0

    papers_service.add_tag(db, pid, "tag-one")
    papers_service.add_tag(db, pid, "tag-two")
    assert papers_service.get_paper(cfg, db, pid)["tags"] == ["tag-one", "tag-two"]
    papers_service.remove_tag(db, pid, "tag-one")
    assert papers_service.get_paper(cfg, db, pid)["tags"] == ["tag-two"]

    cite = papers_service.cite_paper(db, pid, "bibtex")
    assert cite["paper_id"] == pid and "Edited" in cite["text"]
    gbt = papers_service.cite_paper(db, pid, "gbt7714")
    assert gbt["format"] == "gbt7714" and gbt["text"]
    bulk = papers_service.export_citations(db, [pid, pid2, 99999], "bibtex")
    assert "Edited" in bulk and "Other work" in bulk
    sim = papers_service.similar(db, pid, top=5)
    assert sim["paper_id"] == pid and "items" in sim

    deleted = papers_service.delete_paper(cfg, db, pid2, delete_managed=False)
    assert deleted["ok"] is True
    assert db.paper_row(pid2) is None and db.paper_row(pid) is not None
    with pytest.raises(papers_service.PaperNotFound):
        papers_service.delete_paper(cfg, db, pid2)


def test_assets_service_resolve_and_status(tmp_path, db):
    cfg = _cfg(tmp_path)
    from lithub.asset_store import AssetStore
    pid = _paper(db, "assets/one")
    store = AssetStore(cfg, db, root=tmp_path)
    pdf = b"%PDF-1.4 service asset " + b"x" * 80
    res = store.upload_pdf(paper_id=pid, filename="svc.pdf", data=pdf,
                           idempotency_key="svc-up-1")
    path, row = assets_service.resolve_file(cfg, db, pid, "pdf")
    assert path.is_file() and row["kind"] == "pdf"
    assert path.read_bytes() == pdf
    with pytest.raises(assets_service.FileNotFound):
        assets_service.resolve_file(cfg, db, pid, "md")
    with pytest.raises(assets_service.FileNotFound):
        assets_service.resolve_file(cfg, db, 99999, "pdf")
    # mark duplicate bookkeeping via the service (never touches bytes)
    link_id = db.get_file(pid, "pdf")["id"]
    assert assets_service.set_file_status(db, link_id, "ignored") is True
    assert db.get_file(pid, "pdf")["status"] == "ignored"
    assert assets_service.set_file_status(db, link_id, "indexed") is True
    assert path.read_bytes() == pdf


def test_merge_service_merge_undo_and_duplicates(tmp_path, db):
    a = _paper(db, "merge/a", title="Same work", doi="10.1/dup")
    b = _paper(db, "merge/b", title="Same work", doi="10.1/dup")
    db.add_tag(b, "from-drop")
    res = merge_service.merge_papers(db, a, b)
    assert res["kept"] == "merge/a" and res["dropped"] == "merge/b"
    mid = res["merge_log_id"]
    assert db.paper_row(b) is None
    assert merge_service.list_merges(db)[0]["id"] == mid
    undone = merge_service.undo_merge(db, mid)
    assert undone["restored_paper_id"] == b
    assert db._conn.execute("SELECT undone FROM merge_log WHERE id=?",
                            (mid,)).fetchone()[0] == 1
    assert db.paper_row(b) is not None
    with pytest.raises(KeyError):
        merge_service.undo_merge(db, 99999)

    rep = merge_service.duplicate_report(db)
    assert "duplicate_files" in rep and "duplicate_dois" in rep
    sp = merge_service.suspected_pairs(db, 0.65, limit=5)
    assert sp["count"] >= 0 and "items" in sp
    assert merge_service.mark_duplicate_files(db)["files_marked"] >= 0
    assert merge_service.rollback_duplicate_marks(db)["files_restored"] >= 0
    assert merge_service.version_conflicts(db)["count"] == 0
    assert merge_service.duplicate_file_groups(db)["count"] >= 0


def test_library_service_groups_and_managed_library(tmp_path, db):
    cfg = _cfg(tmp_path)
    p1 = _paper(db, "lib/p1", title="Lib Paper One")
    p2 = _paper(db, "lib/p2", title="Lib Paper Two")
    g = library_service.create_group(db, "Manual G", "manual", {})
    gid = g["group_id"]
    assert g["name"] == "Manual G" and g["kind"] == "manual"
    assert [x["id"] for x in library_service.list_groups(db)] == [gid]
    assert [x["id"] for x in library_service.list_groups(db, "manual")] == [gid]
    assert library_service.list_groups(db, "smart") == []
    gp = library_service.group_papers(db, gid, [p1, p2], "add")
    assert gp == {"changed": 2}
    gp = library_service.group_papers(db, gid, [p1], "remove")
    assert gp == {"changed": 1}
    assert library_service.group_papers(db, 99999, [p1], "add") is None
    upd = library_service.update_group(db, gid, {"name": "Renamed G"})
    assert upd["name"] == "Renamed G"
    assert library_service.update_group(db, 99999, {"name": "x"}) is None
    assert library_service.delete_group(db, gid) is True
    assert library_service.delete_group(db, gid) is False

    # managed library summary / verify path works through the service
    adopt = library_service.library_adopt(cfg, db, [p1])
    assert adopt["total"] == 1 and "errors" in adopt
    all_adopt = library_service.library_adopt(cfg, db, None)
    assert "total" in all_adopt
    migrated = library_service.library_migrate(cfg, db)
    assert "bytes_library" in migrated and "bytes_mineru" in migrated
    verify = library_service.library_verify(cfg, db)
    assert "papers" in verify and verify["papers"] == 2


def test_settings_service_snapshot_apply_reset(tmp_path, db):
    root = tmp_path / "cfgroot"
    (root / "config").mkdir(parents=True)
    local = root / "config" / "config.local.json"
    local.write_text("{}", encoding="utf-8")
    cfg = Config.load(root)
    snap = settings_service.snapshot(cfg)
    assert "groups" in snap and "errors" in snap
    keys = {s["key"] for g in snap["groups"] for s in g["switches"]}
    assert "connectors.cdp.domain_gate" in keys
    assert "app.pdf_reader" in keys and len(keys) >= 40
    res = settings_service.apply(cfg, {"connectors.cdp.domain_gate": False})
    assert res["ok"] == ["connectors.cdp.domain_gate"] and res["errors"] == {}
    assert cfg.get("connectors.cdp.domain_gate") is False
    assert json.loads(local.read_text(encoding="utf-8"))["connectors"]["cdp"]["domain_gate"] is False
    bad = settings_service.apply(cfg, {"connectors.cdp.domain_gate": True,
                                       "connectors.scihub.max_retries": "abc"})
    assert bad["ok"] == [] and "connectors.scihub.max_retries" in bad["errors"]
    assert cfg.get("connectors.cdp.domain_gate") is False
    reset = settings_service.reset(cfg, ["connectors.cdp.domain_gate"])
    assert reset["ok"] == ["connectors.cdp.domain_gate"]
    assert cfg.get("connectors.cdp.domain_gate") is True


def test_importing_service_folder_import_and_enrich_wrapper(tmp_path, db, papers_root):
    cfg = _cfg(tmp_path)
    report = importing_service.import_folder(cfg, db, str(papers_root), enrich=False)
    assert len(report.papers) == 3 and all(p.created for p in report.papers)
    assert db.stats()["papers"] == 3
    rows = papers_service.search(db)
    assert {r["folder"] for r in rows} == {
        "2023_Test_catalyst_low_temperature",
        "2025_Experimental_heat_transfer_exchanger",
        "2021_Pdf_only_paper_no_md"}
    # re-import is idempotent (non-destructive)
    report2 = importing_service.import_folder(cfg, db, str(papers_root), enrich=False)
    assert db.stats()["papers"] == 3 and not any(p.created for p in report2.papers)
    with pytest.raises(ValueError):
        importing_service.import_folder(cfg, db, str(tmp_path / "missing"), enrich=False)
    # enrich wrapper rejects a missing paper before any network call
    with pytest.raises(papers_service.PaperNotFound):
        importing_service.enrich_paper(cfg, db, 99999)
    with pytest.raises(papers_service.PaperNotFound):
        importing_service.enrich_smart(cfg, db, 99999)


def test_routes_and_cli_share_service_results(client):
    """The legacy and v1 routes return exactly what the service returns."""
    import lithub.main as m
    assert client.get("/api/v1/stats").json() == papers_service.stats(m.db)
    assert client.get("/api/v1/papers?sort=year_desc").json() == \
        papers_service.search(m.db, sort="year_desc")
    assert client.get("/api/v1/settings").json() == \
        settings_service.snapshot(m.cfg)
    assert client.get("/api/v1/merges").json() == merge_service.list_merges(m.db, 50)
    assert client.get("/api/v1/groups").json() == library_service.list_groups(m.db)


def test_delete_managed_rolls_back_file_and_records_failure(tmp_path, db, monkeypatch):
    from lithub.asset_store import AssetStore

    cfg = _cfg(tmp_path)
    pid = _paper(db)
    store = AssetStore(cfg, db)
    asset = store.upload_pdf(paper_id=pid, filename="rollback.pdf",
                             data=b"%PDF-1.4 rollback", idempotency_key="delete-rollback")
    path = Path(asset["path"])
    create_job = db._create_job_in_tx

    def fail_delete_audit(conn, kind, paper_id, status, detail):
        if status == "done":
            raise OSError("injected delete error")
        return create_job(conn, kind, paper_id, status, detail)

    monkeypatch.setattr(db, "_create_job_in_tx", fail_delete_audit)
    with pytest.raises(OSError, match="injected delete error"):
        papers_service.delete_paper(cfg, db, pid, delete_managed=True)
    assert path.read_bytes() == b"%PDF-1.4 rollback"
    assert db.paper_row(pid)
    job = db._conn.execute("SELECT status, detail FROM jobs WHERE kind='remove_paper'").fetchone()
    assert job["status"] == "error"
    assert "injected delete error" in job["detail"]
