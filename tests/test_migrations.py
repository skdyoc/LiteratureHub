"""Explicit v1 -> v2 asset migration tests (temporary databases only)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lithub.db import Database
from lithub.migrations import migrate_database
from conftest import open_test_db


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed_v1(root: Path) -> tuple[Path, list[dict]]:
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from lithub.migrations import create_v1_database
    create_v1_database(db_path)
    db = open_test_db(db_path)
    papers = [db.upsert_paper(f"P{i}", import_root="scan")[0] for i in range(1, 5)]
    ext = root / "external"
    ext.mkdir()

    # P1: pdf + md + image + duplicate status on image? keep normal
    pdf1 = ext / "paper.pdf"
    pdf1.write_bytes(b"%PDF-1.4 normal one")
    db.upsert_file(papers[0], "pdf", pdf1, "paper.pdf", _sha(pdf1.read_bytes()),
                   pdf1.stat().st_size, "2026-01-01T00:00:00+00:00")
    md1 = ext / "full.md"
    md1.write_text("# Paper one\n\nbody marker", encoding="utf-8")
    db.upsert_file(papers[0], "md", md1, "full.md", _sha(md1.read_bytes()),
                   md1.stat().st_size, "2026-01-01T00:00:00+00:00")
    img1 = ext / "images" / "a.jpg"
    img1.parent.mkdir()
    img1.write_bytes(b"jpg-data")
    db.upsert_file(papers[0], "image", img1, "images/a.jpg",
                   _sha(img1.read_bytes()), img1.stat().st_size,
                   "2026-01-01T00:00:00+00:00")

    # P2/P3: two legacy rows resolving to the SAME managed copy + same sha
    managed_dir = root / "data" / "library"
    managed_dir.mkdir(parents=True, exist_ok=True)
    managed = managed_dir / "Shared.pdf"
    shared_bytes = b"%PDF-1.4 shared managed copy"
    managed.write_bytes(shared_bytes)
    for i, pid in enumerate((papers[1], papers[2])):
        src = ext / f"shared_{i}.pdf"
        src.write_bytes(shared_bytes)
        db.upsert_file(pid, "pdf", src, "paper.pdf", _sha(shared_bytes),
                       len(shared_bytes), "2026-01-01T00:00:00+00:00")
    # mark both rows as managed_name pointing at Shared.pdf (raw SQL because
    # upsert_file's legacy signature has no managed_name argument)
    with db.tx() as c:
        c.execute(
            "UPDATE files SET managed=1, managed_name='Shared.pdf' "
            "WHERE paper_id IN (?,?) AND kind='pdf'", (papers[1], papers[2]))
        # image row marked duplicate to verify status preservation
        c.execute("UPDATE files SET status='duplicate' WHERE paper_id=? "
                  "AND kind='image'", (papers[0],))

    # P4: external file missing -> must be marked missing, never guessed
    missing = ext / "gone" / "paper.pdf"
    missing.parent.mkdir()
    # a same-named unrelated file exists elsewhere; must NOT be guessed
    (root / "data" / "library" / "paper.pdf").write_bytes(b"%PDF unrelated")
    db.upsert_file(papers[3], "pdf", missing, "paper.pdf", _sha(b"dead" * 4),
                   16, "2026-01-01T00:00:00+00:00")
    with db.tx() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM files ORDER BY id")]
    db.close()
    return db_path, rows


def test_migration_backup_manifest_shadow_switch_and_idempotent(tmp_path):
    root = tmp_path / "lib"
    db_path, old_rows = _seed_v1(root)
    # capture external originals before migration
    external_files = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in (root / "external").rglob("*") if p.is_file()}
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    assert res["status"] == "migrated"
    assert res["counts_before"]["files"] == len(old_rows)
    assert res["counts_before"]["papers"] == 4
    assert res["schema_version_before"] == 1 and res["schema_version_after"] == 2

    # backup + manifest
    backup = Path(res["backup_path"])
    manifest_path = Path(res["manifest_path"])
    report_path = backup.parent / "report.json"
    assert backup.is_file() and manifest_path.is_file() and report_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "completed"
    assert manifest["migration_id"] == res["migration_id"]
    assert manifest["backup_sha256"] == res["backup_sha256"]
    assert _sha(backup.read_bytes()) == manifest["backup_sha256"]
    assert manifest["tables"]["files"] == len(old_rows)
    assert manifest["tables"]["papers"] == 4
    assert manifest["schema_version_after"] == 2
    # backup is a consistent pre-migration v1 snapshot
    with sqlite3.connect(backup) as bc:
        assert bc.execute("SELECT COUNT(*) FROM files").fetchone()[0] == len(old_rows)
        t = bc.execute("SELECT type FROM sqlite_master WHERE name='files'").fetchone()[0]
        assert t == "table"
    # external originals untouched by migration
    for p, (data, mt) in external_files.items():
        assert p.read_bytes() == data and p.stat().st_mtime_ns == mt

    # migrated db structure + data
    with sqlite3.connect(db_path) as con:
        con.row_factory = sqlite3.Row
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "2"
        objs = {r["name"]: r["type"] for r in con.execute(
            "SELECT name, type FROM sqlite_master WHERE name IN "
            "('files','files_legacy','assets','asset_origins','paper_assets',"
            "'asset_components','asset_operations','schema_migrations')")}
        assert objs == {
            "files": "view", "files_legacy": "table", "assets": "table",
            "asset_origins": "table", "paper_assets": "table",
            "asset_components": "table", "asset_operations": "table",
            "schema_migrations": "table",
        }
        # files view is 1:1 with the old rows immediately after migration
        view_rows = [dict(r) for r in con.execute(
            "SELECT id, paper_id, kind, path, rel_path, sha256, size, mtime, "
            "status, created_at, managed, managed_name FROM files ORDER BY id")]
        old_cmp = [{k: r[k] for k in view_rows[0]} for r in old_rows]
        assert view_rows == old_cmp
        assert con.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0] == len(old_rows)
        # every legacy row has a link preserving legacy_file_id
        links = [dict(r) for r in con.execute(
            "SELECT * FROM paper_assets WHERE legacy_file_id IS NOT NULL "
            "ORDER BY legacy_file_id")]
        assert [l["legacy_file_id"] for l in links] == [r["id"] for r in old_rows]
        md_links = [l for l in links if l["asset_id"] in {
            r["asset_id"] for r in con.execute(
                "SELECT asset_id FROM assets WHERE kind='md'")}]
        assert md_links and all(l["search_enabled"] == 1 for l in md_links)
        # shared managed file+sha merged into ONE asset with TWO links + origins
        shared_assets = list(con.execute(
            "SELECT asset_id, sha256, storage_rel FROM assets WHERE kind='pdf' "
            "AND sha256=?", (_sha(b"%PDF-1.4 shared managed copy"),)))
        assert len(shared_assets) == 1
        aid = shared_assets[0]["asset_id"]
        assert con.execute("SELECT COUNT(*) FROM paper_assets WHERE asset_id=?",
                           (aid,)).fetchone()[0] == 2
        origins = [dict(r) for r in con.execute(
            "SELECT origin_kind, path_raw, path_norm FROM asset_origins "
            "WHERE asset_id=? ORDER BY origin_id", (aid,))]
        assert sum(1 for o in origins if o["origin_kind"] == "original") == 2
        assert sum(1 for o in origins if o["origin_kind"] == "managed") == 1
        # missing external file is available=missing, no guessed path
        missing_rows = list(con.execute(
            "SELECT a.asset_id, a.status, a.origin_path, a.storage_rel "
            "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.paper_id=4"))
        assert len(missing_rows) == 1
        assert missing_rows[0]["status"] == "missing"
        assert missing_rows[0]["origin_path"].endswith(str(Path("gone") / "paper.pdf"))
        assert missing_rows[0]["storage_rel"].replace("\\", "/").endswith(
            "gone/paper.pdf")
        # image component attached to paper 1's md asset
        assert con.execute(
            "SELECT COUNT(*) FROM asset_components WHERE relation='image' "
            "AND relative_path='images/a.jpg'").fetchone()[0] == 1
        # statuses preserved
        dup = con.execute("SELECT status FROM files WHERE kind='image'").fetchone()[0]
        assert dup == "duplicate"
        mig_rows = con.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert mig_rows == 1
        # readonly triggers reject every write
        for sql in (
            "INSERT INTO files(paper_id,kind,path,rel_path,sha256,size,created_at) "
            "VALUES(1,'pdf','x','x','x',1,'now')",
            "UPDATE files SET status='indexed'",
            "DELETE FROM files",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="read-only legacy view"):
                con.execute(sql)

    # idempotent second run: no new backup/rows
    n_backups = len(list((root / "data" / "backups").iterdir()))
    res2 = migrate_database(db_path, root=root)
    assert res2["ok"] and res2["status"] == "already_migrated"
    assert res2["manifest_sha256"] == res["manifest_sha256"]
    assert res2["manifest_sha256"] == _sha(manifest_path.read_bytes())
    assert len(list((root / "data" / "backups").iterdir())) == n_backups
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == len(old_rows) - 1
        assert con.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1

    # legacy file status API / get_file semantics still work after migration
    from lithub.asset_store import AssetStore
    db = open_test_db(db_path)
    try:
        rows = db._conn.execute(
            "SELECT pa.legacy_file_id, pa.link_id, pa.asset_id FROM paper_assets pa "
            "WHERE pa.legacy_file_id IS NOT NULL ORDER BY pa.legacy_file_id").fetchall()
        lid = int(rows[0]["legacy_file_id"])
        assert db.set_file_status(lid, "duplicate") is True
        assert db._conn.execute(
            "SELECT status FROM files WHERE id=?", (lid,)).fetchone()["status"] == "duplicate"
        assert db.set_file_status(lid, "indexed") is True
        assert db.get_file(1, "pdf") is not None
        # legacy id and asset id both resolvable in API-shaped paper_files
        pf = AssetStore(None, db, root=root).paper_files(1)
        pdf_row = next(f for f in pf if f["kind"] == "pdf")
        assert pdf_row["id"] == pdf_row["legacy_file_id"]
        assert pdf_row["asset_id"]
        # new v2 links get ids outside the legacy id space and the old view
        # still shows the legacy row with its original id
        max_legacy = db._conn.execute(
            "SELECT COALESCE(MAX(id),0) FROM files_legacy").fetchone()[0]
        store = AssetStore(None, db, root=root)
        new_up = store.upload_pdf(paper_id=None, folder="new-v2-paper",
                                  filename="new.pdf",
                                  data=b"%PDF-1.4 new v2 upload",
                                  idempotency_key="mig-new-upload")
        assert new_up["link_id"] > max_legacy
        legacy_still = db._conn.execute(
            "SELECT id FROM files WHERE id=?", (lid,)).fetchone()
        assert legacy_still and legacy_still["id"] == lid
        # old asset/link row remains available in the audit tables
        assert db._conn.execute(
            "SELECT 1 FROM paper_assets WHERE legacy_file_id=?", (lid,)).fetchone()
    finally:
        db.close()


@pytest.mark.parametrize("failpoint", ["after_shadow", "after_validation",
                                       "before_commit"])
def test_migration_failure_rolls_back_everything(tmp_path, failpoint):
    root = tmp_path / "lib"
    db_path, old_rows = _seed_v1(root)
    res = migrate_database(db_path, root=root, failpoint=failpoint)
    assert res["ok"] is False and res["status"] == "failed"
    assert failpoint in " ".join(res["errors"])
    # all-or-nothing rollback: v1 table/counts intact, no v2 shadow objects
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "1"
        assert con.execute("SELECT type FROM sqlite_master WHERE name='files'"
                           ).fetchone()[0] == "table"
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('files_legacy','assets','asset_origins','paper_assets',"
            "'asset_components','asset_operations','schema_migrations')")}
        assert names == set()
        assert con.execute("SELECT COUNT(*) FROM files").fetchone()[0] == len(old_rows)
    # backup + failed manifest/report remain for diagnosis, DB is retryable
    backup = Path(res["backup_path"])
    manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
    assert backup.is_file() and manifest["status"] == "failed"
    assert manifest["errors"]
    assert (backup.parent / "report.json").is_file()
    retry = migrate_database(db_path, root=root)
    assert retry["ok"] and retry["status"] == "migrated"


def test_migration_aborts_on_managed_sha_mismatch(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    # managed copy exists but bytes differ from the row's stored sha/size
    managed = root / "data" / "library" / "Wrong.pdf"
    managed.parent.mkdir(parents=True)
    managed.write_bytes(b"%PDF different than row says")
    from lithub.migrations import create_v1_database
    create_v1_database(db_path)
    db = open_test_db(db_path)
    pid, _ = db.upsert_paper("P1", import_root="scan")
    src = root / "external" / "paper.pdf"
    src.parent.mkdir()
    src.write_bytes(b"%PDF row bytes")
    db.upsert_file(pid, "pdf", src, "paper.pdf", _sha(b"%PDF row bytes"),
                   len(b"%PDF row bytes"), "")
    with db.tx() as c:
        c.execute("UPDATE files SET managed=1, managed_name='Wrong.pdf'")
    db.close()
    res = migrate_database(db_path, root=root)
    assert res["ok"] is False and res["status"] == "failed"
    assert "shadow validation failed" in " ".join(res["errors"]).lower()
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "1"
        assert con.execute("SELECT type FROM sqlite_master WHERE name='files'"
                           ).fetchone()[0] == "table"


def test_migration_refuses_real_library_without_explicit_opt_in(tmp_path,
                                                                 monkeypatch):
    # Pretend a temp folder is the package root; the guard must refuse a
    # data/library5r.db there unless allow_real_data=True is explicit.
    from lithub import config
    monkeypatch.setattr(config, "PACKAGE_ROOT", tmp_path)
    real = tmp_path / "data" / "library5r.db"
    real.parent.mkdir()
    from lithub.migrations import create_v1_database
    create_v1_database(real)
    db = open_test_db(real)
    pid, _ = db.upsert_paper("P1")
    f = tmp_path / "x.pdf"
    f.write_bytes(b"%PDF x")
    db.upsert_file(pid, "pdf", f, "paper.pdf", _sha(f.read_bytes()), 6, "")
    db.close()
    res = migrate_database(real, root=tmp_path)
    assert res["ok"] is False and res["status"] == "refused"
    assert "allow_real_data" in " ".join(res["errors"])
    assert not (tmp_path / "data" / "backups").exists()
    # corrupted/non-sqlite file also fails cleanly without partial objects
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database at all")
    res2 = migrate_database(bad, root=tmp_path)
    assert res2["ok"] is False and res2["status"] == "failed"


def test_real_library_guard_uses_runtime_root_and_configured_db(tmp_path, monkeypatch):
    """Guard must cover frozen/default_root and configured database.path,
    not only PACKAGE_ROOT/data/library5r.db."""
    from lithub import config
    from lithub.migrations.v1_to_v2 import _is_real_library
    installed = tmp_path / "installed"
    bundle = tmp_path / "bundle"
    installed.mkdir(); bundle.mkdir()
    monkeypatch.setattr(config, "PACKAGE_ROOT", bundle)
    monkeypatch.setattr(config, "default_root", lambda: installed)
    cfgdir = installed / "config"
    cfgdir.mkdir()
    (cfgdir / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/custom_real.db"}}), encoding="utf-8")
    custom = installed / "data" / "custom_real.db"
    custom.parent.mkdir(parents=True)
    custom.write_bytes(b"")
    assert _is_real_library(custom) is True
    res = migrate_database(custom, root=installed)
    assert res["ok"] is False and res["status"] == "refused"
    assert "allow_real_data" in " ".join(res["errors"])
    assert _is_real_library(installed / "data" / "library5r.db") is True
    other = tmp_path / "copy" / "data" / "library5r.db"
    other.parent.mkdir(parents=True)
    assert _is_real_library(other) is False


def _attach_v1_file(db, paper_id, root, filename, data, kind="pdf"):
    f = root / "external" / filename
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
    db.upsert_file(paper_id, kind, f, filename, _sha(data), len(data), "")


def test_merge_undo_preserves_migrated_legacy_files(tmp_path):
    root = tmp_path / "lib"
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    from lithub.migrations import create_v1_database
    create_v1_database(db_path)
    v1 = open_test_db(db_path)
    a, _ = v1.upsert_paper("A", import_root="scan")
    b, _ = v1.upsert_paper("B", import_root="scan")
    _attach_v1_file(v1, a, root, "a.pdf", b"%PDF-1.4 A", "pdf")
    _attach_v1_file(v1, b, root, "b.pdf", b"%PDF-1.4 B", "pdf")
    _attach_v1_file(v1, b, root, "b.md", b"# B body", "md")
    v1.close()
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    db = open_test_db(db_path)
    try:
        assert db.is_v2
        legacy_before = db._conn.execute(
            "SELECT COUNT(*) FROM files_legacy").fetchone()[0]
        assert legacy_before == 3
        mid = db.merge_papers(a, b)["merge_log_id"]
        # legacy rows must survive merge (no FK cascade) and view must show
        # keep's moved files via paper_assets ownership
        assert db._conn.execute(
            "SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
        keep_files = db._conn.execute(
            "SELECT kind, COUNT(*) FROM files WHERE paper_id=? GROUP BY kind",
            (a,)).fetchall()
        counts = {r[0]: r[1] for r in keep_files}
        assert counts.get("pdf", 0) == 2 and counts.get("md", 0) == 1
        assert db.get_file(a, "pdf") is not None and db.get_file(a, "md") is not None
        undo = db.undo_merge(mid)
        assert undo["restored_paper_id"] == b
        assert db._conn.execute(
            "SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
        assert db.get_file(b, "pdf") is not None and db.get_file(b, "md") is not None
        assert db._conn.execute(
            "SELECT COUNT(*) FROM files WHERE paper_id=?", (b,)).fetchone()[0] == 2
    finally:
        db.close()


def test_migration_refuses_non_empty_non_library_db_without_writing(tmp_path):
    p = tmp_path / "dummy.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE dummy(x INTEGER)")
    con.commit()
    con.close()
    before = _sha(p.read_bytes())
    res = migrate_database(p, root=tmp_path)
    assert res["ok"] is False and res["status"] == "failed"
    assert _sha(p.read_bytes()) == before
    assert not (tmp_path / "data" / "backups").exists()


def test_manifest_sha256_matches_final_manifest(tmp_path):
    root = tmp_path / "lib"
    db_path, _rows = _seed_v1(root)
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    manifest_path = Path(res["manifest_path"])
    assert res["manifest_sha256"] == _sha(manifest_path.read_bytes())
    with sqlite3.connect(db_path) as con:
        row = con.execute(
            "SELECT report_json FROM schema_migrations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        db_report = json.loads(row[0])
        assert db_report["manifest_sha256"] == res["manifest_sha256"]


def test_set_file_status_cannot_resurrect_superseded_legacy_file(tmp_path):
    from lithub.asset_store import AssetStore
    from lithub.config import Config
    root = tmp_path / "lib"
    db_path, _rows = _seed_v1(root)
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    db = open_test_db(db_path)
    try:
        cfg = Config.load(root)
        store = AssetStore(cfg, db)
        old = db._conn.execute(
            "SELECT l.id FROM files_legacy l JOIN paper_assets pa "
            "ON pa.legacy_file_id=l.id WHERE pa.paper_id=? AND pa.status='indexed' "
            "ORDER BY l.id LIMIT 1", (1,)).fetchone()
        # pick a paper with a pdf legacy link
        row = db._conn.execute(
            "SELECT pa.paper_id, pa.link_id, pa.legacy_file_id FROM paper_assets pa "
            "JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.legacy_file_id IS NOT NULL AND a.kind='pdf' LIMIT 1").fetchone()
        assert row is not None
        pid = int(row["paper_id"])
        old_fid = int(row["legacy_file_id"])
        store.upload_pdf(paper_id=pid, filename="new.pdf",
                         data=b"%PDF-1.4 new version", idempotency_key="new-v")
        assert db._conn.execute(
            "SELECT status FROM paper_assets WHERE legacy_file_id=?",
            (old_fid,)).fetchone()[0] == "superseded"
        assert db.set_file_status(old_fid, "indexed") is False
        assert db._conn.execute(
            "SELECT status FROM paper_assets WHERE legacy_file_id=?",
            (old_fid,)).fetchone()[0] == "superseded"
        assert db._conn.execute(
            "SELECT status FROM files_legacy WHERE id=?", (old_fid,)).fetchone()[0] == "indexed"
        view_ids = [r[0] for r in db._conn.execute(
            "SELECT id FROM files WHERE paper_id=? AND kind='pdf'", (pid,))]
        assert old_fid not in view_ids
    finally:
        db.close()


def test_non_v1_db_with_foreign_files_table_rejected_before_backup(tmp_path):
    p = tmp_path / "foreign-files.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE files(id INTEGER, dummy TEXT)")
    con.execute("INSERT INTO files(id, dummy) VALUES (1, 'x')")
    con.commit()
    con.close()
    before = _sha(p.read_bytes())
    res = migrate_database(p, root=tmp_path)
    assert res["ok"] is False and res["status"] == "failed"
    assert any("not a LiteratureHub library" in e or "missing columns" in e
               for e in res["errors"])
    assert _sha(p.read_bytes()) == before
    assert not (tmp_path / "data" / "backups").exists()


def test_real_library_guard_handles_frozen_root_and_long_path_prefix(
        tmp_path, monkeypatch):
    """The guard must cover the frozen-exe default_root and configured
    database.path even when the path uses a ``\\\\?\\`` long-path prefix."""
    from lithub import config
    from lithub.migrations.v1_to_v2 import _is_real_library

    installed = tmp_path / "installed"
    bundle = tmp_path / "bundle"
    (installed / "data").mkdir(parents=True)
    bundle.mkdir()
    real = installed / "data" / "library5r.db"
    real.write_bytes(b"")
    monkeypatch.setattr(config, "PACKAGE_ROOT", bundle)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(installed / "LiteratureHub.exe"))
    assert config.frozen() is True
    assert config.default_root().resolve() == installed.resolve()
    assert _is_real_library(real) is True
    real_lp = Path("\\\\?\\" + str(real))
    assert _is_real_library(real_lp) is True
    res = migrate_database(real_lp, root=installed)
    assert res["ok"] is False and res["status"] == "refused"
    assert "allow_real_data" in " ".join(res["errors"])
    assert not (installed / "data" / "backups").exists()

    root2 = tmp_path / "root2"
    (root2 / "data").mkdir(parents=True)
    (root2 / "config").mkdir()
    custom = tmp_path / "elsewhere" / "custom_real.db"
    custom.parent.mkdir(parents=True)
    custom.write_bytes(b"")
    monkeypatch.setattr(config, "PACKAGE_ROOT", root2)
    monkeypatch.setattr(config, "default_root", lambda: root2)
    (root2 / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": str(custom)}}), encoding="utf-8")
    assert _is_real_library(custom) is True
    custom_lp = Path("\\\\?\\" + str(custom))
    assert _is_real_library(custom_lp) is True
    res2 = migrate_database(custom_lp, root=root2)
    assert res2["ok"] is False and res2["status"] == "refused"
    assert not (root2 / "data" / "backups").exists()
    # A long-prefixed database.path in the local config must match the plain
    # spelling as well.
    (root2 / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "\\\\?\\" + str(custom)}}),
        encoding="utf-8")
    assert _is_real_library(custom) is True
    assert _is_real_library(custom_lp) is True


def test_non_v1_wal_database_is_rejected_without_modifying_sidecars(tmp_path):
    """Reproduce a crashed WAL-mode foreign DB: precheck must not checkpoint
    it, grow the main file or delete/rewrite -wal/-shm."""
    foreign = tmp_path / "foreign_wal.db"
    child_code = (
        "import os, sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute('CREATE TABLE files(id INTEGER, dummy TEXT)')\n"
        "for i in range(80):\n"
        "    c.execute('INSERT INTO files(id, dummy) VALUES(?, ?)', "
        "(i, 'x' * 120))\n"
        "c.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", child_code, str(foreign)], check=True)
    side_files = sorted(tmp_path.glob("foreign_wal.db*"))
    names = {p.name for p in side_files}
    assert {"foreign_wal.db", "foreign_wal.db-wal",
            "foreign_wal.db-shm"} <= names
    before = {p.name: p.read_bytes() for p in side_files}
    assert len(before["foreign_wal.db-wal"]) > 0
    res = migrate_database(foreign, root=tmp_path)
    assert res["ok"] is False and res["status"] == "failed"
    assert any("not a LiteratureHub library" in e or "missing columns" in e
               for e in res["errors"])
    assert not (tmp_path / "data" / "backups").exists()
    after = {p.name: p.read_bytes()
             for p in sorted(tmp_path.glob("foreign_wal.db*"))}
    assert after == before


def test_valid_v1_wal_database_migrates_with_wal_contents_backed_up(tmp_path):
    """A legitimate v1 DB left with an uncheckpointed WAL (e.g. crash) must
    still be backed up from a consistent view of the WAL and migrate."""
    root = tmp_path / "lib"
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    ext = root / "external" / "paper.pdf"
    ext.parent.mkdir(parents=True)
    ext.write_bytes(b"%PDF-1.4 valid wal old backup")
    repo_root = str(Path(__file__).resolve().parents[1])
    child_code = (
        "import hashlib, os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "from lithub.core.lock import acquire_write_lease\n"
        "from lithub.db import Database\n"
        "p = Path(sys.argv[1])\n"
        "root = p.parent.parent\n"
        "lease = acquire_write_lease(root, p, app_version='pytest-child')\n"
        "from lithub.migrations import create_v1_database\n"
        "create_v1_database(p)\n"
        "db = Database.open_write(p, lease=lease, root=root)\n"
        "db._conn.execute('PRAGMA wal_autocheckpoint=0')\n"
        "pid, _ = db.upsert_paper('WalFolder', import_root='scan')\n"
        "f = Path(sys.argv[3])\n"
        "db.upsert_file(pid, 'pdf', f, 'paper.pdf',\n"
        "               hashlib.sha256(f.read_bytes()).hexdigest(),\n"
        "               f.stat().st_size, '')\n"
        "db._conn.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", child_code, str(db_path),
                    repo_root, str(ext)], check=True)
    assert (Path(str(db_path) + "-wal")).is_file()
    assert (Path(str(db_path) + "-wal")).stat().st_size > 0
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    assert res["counts_before"]["papers"] == 1
    assert res["counts_before"]["files"] == 1
    with sqlite3.connect(res["backup_path"]) as bc:
        assert bc.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 1
        assert bc.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


@pytest.mark.parametrize("failpoint", ["after_shadow", "after_validation",
                                       "before_commit"])
def test_failed_migration_manifest_sha256_matches_final_manifest(tmp_path,
                                                                  failpoint):
    root = tmp_path / "lib"
    db_path, _rows = _seed_v1(root)
    res = migrate_database(db_path, root=root, failpoint=failpoint)
    assert res["ok"] is False and res["status"] == "failed"
    assert failpoint in " ".join(res["errors"])
    manifest_path = Path(res["manifest_path"])
    report_path = manifest_path.parent / "report.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert manifest["status"] == "failed"
    final_sha = _sha(manifest_path.read_bytes())
    assert res["manifest_sha256"] == final_sha
    assert report["manifest_sha256"] == final_sha


def test_very_old_v1_backup_without_papers_kind_migrates_cleanly(tmp_path):
    root = tmp_path / "lib"
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    ext = root / "external" / "old.pdf"
    ext.parent.mkdir(parents=True)
    ext.write_bytes(b"%PDF-1.4 old backup")
    con = sqlite3.connect(str(db_path))
    con.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES('schema_version', '1');
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_root TEXT NOT NULL DEFAULT '',
            folder TEXT NOT NULL,
            title TEXT, year INTEGER, journal TEXT, volume TEXT, issue TEXT,
            pages TEXT, doi TEXT, doi_normalized TEXT, abstract TEXT,
            keywords TEXT NOT NULL DEFAULT '[]',
            notes TEXT NOT NULL DEFAULT '',
            pdf_status TEXT NOT NULL DEFAULT 'missing',
            md_status TEXT NOT NULL DEFAULT 'missing',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (import_root, folder)
        );
        CREATE TABLE files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            path TEXT NOT NULL,
            rel_path TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'indexed',
            created_at TEXT NOT NULL
        );
    """)
    con.execute(
        "INSERT INTO papers(id, import_root, folder, title, created_at, "
        "updated_at) VALUES(1, 'scan', 'old', 'Old', 't', 't')")
    con.execute(
        "INSERT INTO files(paper_id, kind, path, rel_path, sha256, size, "
        "mtime, status, created_at) VALUES(1, 'pdf', ?, 'old.pdf', ?, ?, '', "
        "'indexed', 't')",
        (str(ext), _sha(ext.read_bytes()), ext.stat().st_size))
    con.commit()
    con.close()
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    # the backup still has the pre-migration old schema (normalised only
    # inside the migration transaction, after the backup).
    with sqlite3.connect(Path(res["backup_path"])) as bc:
        backup_paper_cols = {r[1] for r in bc.execute(
            "PRAGMA table_info(papers)")}
        assert "kind" not in backup_paper_cols
    with sqlite3.connect(db_path) as con:
        paper_cols = {r[1] for r in con.execute("PRAGMA table_info(papers)")}
        assert "kind" in paper_cols
    db = open_test_db(db_path)
    try:
        assert db.is_v2
        assert db.paper_row(1)["kind"] == "article"
        assert db.get_file(1, "pdf") is not None
    finally:
        db.close()


def test_migration_preserves_legacy_rel_path_with_windows_slashes(tmp_path):
    """Legacy rel_path values that pathnorm would rewrite (backslashes,
    NFD/ trailing dot-space) must migrate byte-for-byte and stay equal
    between files_legacy, paper_assets and the read-only files view."""
    root = tmp_path / "lib"
    db_path, old_rows = _seed_v1(root)
    backslash_rel = ("data\\library\\一种基于可压缩流动原理的大型及超大"
                     "型风电机组设计方法.pdf")
    nfd_rel = "notes\\e\u0301.md. "
    id1, id2 = int(old_rows[0]["id"]), int(old_rows[1]["id"])
    with sqlite3.connect(db_path) as con:
        con.execute("UPDATE files SET rel_path=? WHERE id=?",
                    (backslash_rel, id1))
        con.execute("UPDATE files SET rel_path=? WHERE id=?", (nfd_rel, id2))
        con.commit()
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    view_cols = ("id", "paper_id", "kind", "path", "rel_path", "sha256",
                 "size", "mtime", "status", "created_at", "managed",
                 "managed_name")
    with sqlite3.connect(db_path) as con:
        con.row_factory = sqlite3.Row
        for lid, expected in ((id1, backslash_rel), (id2, nfd_rel)):
            legacy = con.execute(
                "SELECT * FROM files_legacy WHERE id=?", (lid,)).fetchone()
            assert legacy["rel_path"] == expected
            link_rel = con.execute(
                "SELECT rel_path FROM paper_assets WHERE legacy_file_id=?",
                (lid,)).fetchone()[0]
            assert link_rel == expected
            view = con.execute(
                f"SELECT {', '.join(view_cols)} FROM files WHERE id=?",
                (lid,)).fetchone()
            assert view is not None and view["rel_path"] == expected
            assert dict(view) == {k: legacy[k] for k in view_cols}
    db = open_test_db(db_path)
    try:
        assert db.is_v2
        pdf_row = db.get_file(1, "pdf")
        assert pdf_row is not None
        assert pdf_row["rel_path"] == backslash_rel
    finally:
        db.close()


@pytest.mark.parametrize("with_meta", [True, False])
def test_migration_rejects_incomplete_v1_schema_before_backup(tmp_path,
                                                               with_meta):
    """A non-empty foreign DB with files/papers names but missing v1 schema
    columns (or missing meta) must be refused before any backup directory or
    byte change."""
    root = tmp_path / "lib"
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    con = sqlite3.connect(str(db_path))
    if with_meta:
        con.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        con.execute("INSERT INTO meta VALUES('schema_version', '1')")
    con.execute("CREATE TABLE papers(id INTEGER PRIMARY KEY, folder TEXT)")
    con.execute(
        "CREATE TABLE files(id INTEGER PRIMARY KEY, paper_id INTEGER, "
        "kind TEXT, path TEXT, rel_path TEXT, sha256 TEXT, size INTEGER, "
        "mtime TEXT, status TEXT, created_at TEXT)")
    con.commit()
    con.close()
    before = _sha(db_path.read_bytes())
    res = migrate_database(db_path, root=root)
    assert res["ok"] is False and res["status"] == "failed"
    assert _sha(db_path.read_bytes()) == before
    assert not (root / "data" / "backups").exists()
    if with_meta:
        assert any("papers table missing columns" in e
                   for e in res["errors"])
    else:
        assert any("meta table is missing" in e for e in res["errors"])


def test_migration_adds_merge_log_and_paper_tags_columns_and_index_state(tmp_path):
    root = tmp_path / "lib2"
    db_path = root / "data" / "library.db"
    db_path.parent.mkdir(parents=True)
    from lithub.migrations import create_v1_database
    create_v1_database(db_path)
    db = open_test_db(db_path)
    a, _ = db.upsert_paper("A", import_root="scan")
    db.add_tag(a, "legacy-tag")
    with db.tx() as c:
        c.execute(
            "INSERT INTO merge_log(keep_id, drop_id, kept_folder, dropped_folder, "
            "snapshot, undone, created_at) VALUES(?,?,?,?,?,?,?)",
            (a, 999, "A", "B", "{}", 0, "t-old"))
    db.close()
    res = migrate_database(db_path, root=root)
    assert res["ok"], res
    with sqlite3.connect(db_path) as con:
        con.row_factory = sqlite3.Row
        ml_cols = {r[1] for r in con.execute("PRAGMA table_info(merge_log)")}
        assert {"snapshot_version", "merge_algo_version", "schema_version",
                "snapshot_sha256"} <= ml_cols
        old = con.execute("SELECT * FROM merge_log WHERE drop_id=999").fetchone()
        assert old["snapshot"] == "{}" and old["snapshot_version"] is None
        pt = con.execute("SELECT source, source_ref FROM paper_tags").fetchone()
        assert pt["source"] == "legacy" and pt["source_ref"] is None
        assert con.execute("SELECT COUNT(*) FROM asset_index_state").fetchone()[0] ==             con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
        pis = con.execute(
            "SELECT metadata_status, body_status FROM paper_index_status "
            "WHERE paper_id=?", (a,)).fetchone()
        assert pis["metadata_status"] == "stale"
        assert pis["body_status"] == "missing"
        bad = con.execute(
            "SELECT COUNT(*) FROM asset_index_state ais JOIN assets a "
            "ON a.asset_id=ais.asset_id WHERE ais.state='indexed' AND "
            "ais.indexed_sha256<>a.sha256").fetchone()[0]
        assert bad == 0


def test_migration_refuses_backup_dir_inside_existing_backup(tmp_path):
    root = tmp_path / "lib"
    db_path, _rows = _seed_v1(root)
    existing = tmp_path / "existing-bk"
    existing.mkdir()
    (existing / "manifest.json").write_text(json.dumps({
        "kind": "literaturehub-migration-backup", "status": "completed",
        "backup_file": "database.db"}), encoding="utf-8")
    (existing / "database.db").write_bytes(b"dummy backup")
    for target in (existing, existing / "nested"):
        res = migrate_database(db_path, root=root, backup_dir=target)
        assert res["ok"] is False and res["status"] == "refused", res
        assert any("existing backup" in e for e in res["errors"])
    assert not (existing / "nested").exists()
    with sqlite3.connect(db_path) as con:
        assert con.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0] == "1"
    ok = migrate_database(db_path, root=root,
                          backup_dir=tmp_path / "fresh-lib-backups")
    assert ok["ok"] and ok["status"] == "migrated", ok


def test_v2_api_clients_patch_is_explicit_backup_first(tmp_path):
    """An existing schema-v2 database that predates the api_clients table is
    explicitly patched only by migrate --apply, after a backup."""
    from lithub.migrations import check_migration
    root = tmp_path / "libpatch"
    db_path, rows = _seed_v1(root)
    assert migrate_database(db_path, root=root)["ok"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("DROP TABLE api_clients")
        con.commit()
    finally:
        con.close()
    backups = root / "data" / "backups"
    n = len(list(backups.iterdir()))
    chk = check_migration(db_path, root=root)
    assert chk["status"] == "needs_migration" and chk["needs_v2_api_clients_patch"] is True
    assert len(list(backups.iterdir())) == n            # check is read-only
    res = migrate_database(db_path, root=root)
    assert res["ok"] is True and res["status"] == "migrated", res
    assert res["api_clients"] == "created"
    assert Path(res["backup_path"]).is_file()
    assert len(list(backups.iterdir())) == n + 1
    with sqlite3.connect(str(db_path)) as c:
        assert c.execute("SELECT type FROM sqlite_master WHERE name='api_clients'"
                         ).fetchone()[0] == "table"
        assert c.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == len({r["paper_id"] for r in rows})
        mid = c.execute("SELECT migration_id FROM schema_migrations "
                        "WHERE migration_id LIKE 'v2-api-clients-%'").fetchone()
        assert mid
    again = migrate_database(db_path, root=root)
    assert again["ok"] and again["status"] == "already_migrated"
    assert check_migration(db_path, root=root)["status"] == "already_migrated"
