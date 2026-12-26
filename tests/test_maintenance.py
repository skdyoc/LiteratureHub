"""2.0-a.2 maintenance (backup/verify/restore/repair) tests (tmp copies only)."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lithub import __version__, indexing, maintenance
from lithub import config as config_mod
from lithub.asset_store import AssetStore
from lithub.config import Config
from lithub.db import Database
from lithub.migrations import create_v1_database, migrate_database
from conftest import open_test_db


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_library(tmp_path: Path, name: str = "lib") -> dict:
    root = tmp_path / name
    (root / "data").mkdir(parents=True)
    db_path = root / "data" / "library.db"
    create_v1_database(db_path)
    mig = migrate_database(db_path, root=root)
    assert mig["ok"], mig
    db = open_test_db(db_path)
    cfg = Config.load(root)
    store = AssetStore(cfg, db)
    pid, _ = db.upsert_paper("P1", import_root="scan")
    db.set_field(pid, "title", "Paper One", "manual", 1.0)
    db.set_field(pid, "authors", ["Alice"], "manual", 1.0)
    pdf = store.upload_pdf(
        paper_id=pid, filename="paper.pdf",
        data=b"%PDF-1.4 paper one " + b"x" * 80, idempotency_key="up-pdf")
    md = store.md_reconvert(
        paper_id=pid, idempotency_key="md-1",
        md_text="# Paper One\n\n![](images/fig.png)\n\nfullTextMarker alpha",
        images={"images/fig.png": b"FIGDATA-1"})
    db.reindex_fts(pid)
    ext = tmp_path / f"{name}_external.pdf"
    ext.write_bytes(b"%PDF-1.4 external original bytes")
    ext_res = store.observe_file(
        paper_id=pid, kind="pdf", path=ext, rel_path="external.pdf",
        idempotency_key="ext-1", refresh_status=False)
    db.close()
    return {"root": root, "db_path": db_path, "cfg": cfg, "pid": pid,
            "pdf": pdf, "md": md, "image": {**md["image_assets"][0], "origin_path": md["image_assets"][0]["path"]},
            "ext": ext, "ext_asset": ext_res["asset_id"], "migration": mig}


def _backup(root, db_path, cfg, **kw):
    res = maintenance.create_backup(db_path, root=root, cfg=cfg, **kw)
    assert res["ok"], res
    return res


# ------------------------------------------------------- backup + manifest

def test_create_backup_manifest_inventory_and_verify(tmp_path):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    track = [Path(x["origin_path"]) for x in (lib["pdf"], lib["md"], lib["image"])]
    before = {p: (_sha(p), p.stat().st_mtime_ns) for p in track}
    db_before = _sha(db_path)
    bk = _backup(root, db_path, cfg)
    assert bk["status"] == "completed" and bk["ok"] is True
    bk_dir = Path(bk["backup_dir"])
    assert bk_dir.parent == root / "data" / "backups"
    man_path = Path(bk["manifest_path"])
    rep_path = Path(bk["report_path"])
    assert man_path.is_file() and rep_path.is_file()
    man = json.loads(man_path.read_text(encoding="utf-8"))
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    assert man["manifest_version"] == 2
    assert man["kind"] == "literaturehub-backup"
    assert man["status"] == "completed"
    assert man["product_version"] == __version__
    assert man["config_schema_version"] == config_mod.CONFIG_SCHEMA_VERSION == 1
    assert man["db_schema_version"] == 2
    assert man["backup_file"] == "database.db"
    assert man["backup_sha256"] == _sha(bk_dir / "database.db")
    assert man["source_db_sha256"] == db_before
    assert man["counts"]["papers"] == 1
    assert man["counts"]["assets"] == 4
    assert man["digests"]["papers"] == man["papers_rows_sha256"]
    assert man["digests"]["assets"] == man["assets_rows_sha256"]
    assert man["integrity"]["fatal"] == []
    assert man["integrity"]["foreign_key_check"] == []
    # backup DB is a clean single-file rollback-journal copy
    with sqlite3.connect(str(bk_dir / "database.db")) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "2"
    assert not list(bk_dir.glob("database.db-*"))
    # manifest hash recorded in report matches the final manifest bytes
    assert rep["manifest_sha256"] == _sha(man_path)
    assert bk["manifest_sha256"] == _sha(man_path)
    # asset inventory
    assets = man["assets"]
    assert assets["included"] is True
    assert assets["entries"] == 4 and assets["copied"] == 3
    assert assets["external_not_copied"] == 1
    assert assets["missing_on_disk"] == []
    inv = bk_dir / "assets-manifest.jsonl"
    assert inv.is_file() and _sha(inv) == assets["inventory_sha256"]
    rows = [json.loads(l) for l in inv.read_text(encoding="utf-8").splitlines() if l]
    by_id = {r["asset_id"]: r for r in rows}
    for x in (lib["pdf"], lib["md"], lib["image"]):
        r = by_id[x["asset_id"]]
        assert r["copied"] is True and r["backup_rel"].startswith("data/")
        assert r["backup_rel"].startswith("data/library/") or \
            r["backup_rel"].startswith("data/mineru/")
        assert (bk_dir / r["backup_rel"]).is_file()
    ext_entry = by_id[lib["ext_asset"]]
    assert ext_entry["managed"] is False and ext_entry["copied"] is False
    assert ext_entry["backup_rel"] is None
    # external original never copied into backup; source untouched
    assert not any((bk_dir / "data").rglob("external.pdf"))
    assert _sha(db_path) == db_before
    for p, (sha, mt) in before.items():
        assert _sha(p) == sha and p.stat().st_mtime_ns == mt

    # verify: ok
    vb = maintenance.verify_backup(bk_dir, cfg=cfg)
    assert vb["ok"] is True and vb["status"] == "ok", vb
    assert vb["errors"] == [] and vb["warnings"] == []
    # migration backup manifest (v1 format) also verifies
    mig_dir = Path(lib["migration"]["backup_path"]).parent
    vbm = maintenance.verify_backup(mig_dir, cfg=cfg)
    assert vbm["ok"] is True, vbm

    # include_assets=False: inventory rows exist but the backup cannot verify
    # as a restorable asset-complete backup
    bk2 = maintenance.create_backup(db_path, root=root, cfg=cfg,
                                    include_assets=False, label="nobytes")
    assert bk2["ok"]
    man2 = json.loads(Path(bk2["manifest_path"]).read_text(encoding="utf-8"))
    assert man2["assets"]["included"] is False and man2["assets"]["copied"] == 0
    assert not (Path(bk2["backup_dir"]) / "data").exists()
    vb2 = maintenance.verify_backup(bk2["backup_dir"], cfg=cfg)
    assert vb2["ok"] is False
    assert any(e["code"] == "ASSETS_NOT_INCLUDED" for e in vb2["errors"])


def test_verify_backup_detects_tampering_incomplete_and_failures(tmp_path):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])

    def copy_bk(tag):
        d = tmp_path / f"bk-{tag}"
        shutil.copytree(bk_dir, d)
        return d

    # tampered backup db bytes
    d = copy_bk("db")
    p = d / "database.db"
    p.write_bytes(p.read_bytes() + b"tamper")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False and any(e["code"] == "BACKUP_TAMPERED" for e in vb["errors"])

    # tampered inventory
    d = copy_bk("inv")
    inv = d / "assets-manifest.jsonl"
    inv.write_text(inv.read_text(encoding="utf-8") + "{}\n", encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "INVENTORY_TAMPERED" for e in vb["errors"])

    # missing copied asset
    d = copy_bk("asset")
    with sqlite3.connect(str(d / "database.db")) as con:
        arows = con.execute("SELECT asset_id FROM assets ORDER BY asset_id").fetchall()
    inv_lines = [json.loads(l) for l in (d / "assets-manifest.jsonl").read_text(
        encoding="utf-8").splitlines() if l]
    copied = next(e for e in inv_lines if e.get("copied"))
    (d / copied["backup_rel"]).unlink()
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "ASSET_BACKUP_MISSING" for e in vb["errors"])

    # incomplete manifest status
    d = copy_bk("incomplete")
    mp = d / "manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man["status"] = "in_progress"
    mp.write_text(json.dumps(man), encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "BACKUP_INCOMPLETE" for e in vb["errors"])

    # report/manifest mismatch
    d = copy_bk("report")
    rp = d / "report.json"
    rep = json.loads(rp.read_text(encoding="utf-8"))
    rep["manifest_sha256"] = "0" * 64
    rp.write_text(json.dumps(rep), encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "REPORT_MANIFEST_MISMATCH" for e in vb["errors"])

    # missing manifest
    d = copy_bk("nomanifest")
    (d / "manifest.json").unlink()
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "MANIFEST_MISSING" for e in vb["errors"])

    # failed backup retains failed manifest + report and is not overwritten
    bad = tmp_path / "not-a-db.db"
    bad.write_bytes(b"this is not a sqlite database")
    before = _sha(bad)
    fb = maintenance.create_backup(bad, root=tmp_path, cfg=cfg)
    assert fb["ok"] is False and fb["status"] == "failed"
    assert _sha(bad) == before
    fman = json.loads(Path(fb["manifest_path"]).read_text(encoding="utf-8"))
    assert fman["status"] == "failed" and fman["errors"]
    assert Path(fb["report_path"]).is_file()
    assert maintenance.verify_backup(fb["backup_dir"], cfg=cfg)["ok"] is False
    # existing backup dir may not be used as a target root
    ro = maintenance.create_backup(db_path, root=root, cfg=cfg,
                                   backup_dir=bk_dir)
    assert ro["ok"] is False and ro["status"] == "refused"
    assert list(bk_dir.iterdir())  # untouched


# ------------------------------------------------------- verify_library

def test_verify_library_is_readonly_and_reports_problems(tmp_path):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    before_files = {str(p.relative_to(root)): _sha(p)
                    for p in root.rglob("*") if p.is_file()}
    jobs_before = None
    vb = maintenance.verify_library(db_path, root=root, cfg=cfg)
    assert vb["ok"] is True, vb
    assert vb["errors"] == []
    assert vb["missing_pdf"] == 0 and vb["missing_md"] == 0
    assert vb["missing_assets"] == 0 and vb["missing_images"] == 0
    assert not (Path(str(db_path) + "-wal")).exists()
    assert not (Path(str(db_path) + "-shm")).exists()
    after_files = {str(p.relative_to(root)): _sha(p)
                   for p in root.rglob("*") if p.is_file()}
    assert after_files == before_files           # no writes, no new files
    assert not (root / "data" / "backups" / ("fake")).exists()

    # missing image + tampered pdf
    img_path = Path(lib["image"]["path"])
    pdf_path = Path(lib["pdf"]["origin_path"])
    img_saved = img_path.read_bytes()
    pdf_saved = pdf_path.read_bytes()
    img_path.unlink()
    vb = maintenance.verify_library(db_path, root=root, cfg=cfg)
    assert vb["ok"] is False
    assert vb["missing_images"] == 1
    assert lib["image"]["asset_id"] in vb["missing_asset_ids"]
    assert any(e["code"] == "ASSET_MISSING" for e in vb["errors"])
    img_path.write_bytes(img_saved)
    pdf_path.write_bytes(b"%PDF-1.4 tampered bytes")
    vb = maintenance.verify_library(db_path, root=root, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] in ("ASSET_SHA_MISMATCH", "ASSET_SIZE_MISMATCH")
               for e in vb["errors"])
    pdf_path.write_bytes(pdf_saved)
    assert maintenance.verify_library(db_path, root=root, cfg=cfg)["ok"] is True

    # destructive DB-level checks on a copy (same root so assets resolve)
    bad_db = root / "data" / "bad-copy.db"
    shutil.copy2(db_path, bad_db)
    with sqlite3.connect(str(bad_db)) as con:
        con.execute("UPDATE papers_fts SET title='WRONG TITLE', md_body='wrong body'")
        con.execute("INSERT INTO papers_fts(papers_id, title, journal, abstract, "
                    "authors_text, keywords, notes, md_body) VALUES(999,'x','','','','','','')")
        con.execute("DELETE FROM paper_index_status")
        con.commit()
    vb = maintenance.verify_library(bad_db, root=root, cfg=cfg)
    codes = {e["code"] for e in vb["errors"]}
    assert vb["ok"] is False
    assert "INDEX_METADATA_DRIFT" in codes
    assert "INDEX_BODY_DRIFT" in codes
    assert "FTS_ORPHAN" in codes
    assert "PAPER_INDEX_STATUS_MISSING" in codes
    # legacy view drift copy
    bad2 = root / "data" / "bad-view.db"
    shutil.copy2(db_path, bad2)
    with sqlite3.connect(str(bad2)) as con:
        con.execute("DROP VIEW files")
        con.execute("CREATE VIEW files AS SELECT * FROM files_legacy")
        con.commit()
    vb2 = maintenance.verify_library(bad2, root=root, cfg=cfg)
    assert vb2["ok"] is False
    codes2 = {e["code"] for e in vb2["errors"]}
    assert "FILES_VIEW_DRIFT" in codes2
    assert "READONLY_TRIGGER_MISSING" in codes2

    # managed_v2.verify_library upgraded: covers images/all assets, keeps keys
    from lithub import managed_v2 as mv2
    img_path.unlink()
    db = open_test_db(db_path)
    try:
        stats = mv2.verify_library(cfg, db)
    finally:
        db.close()
    assert stats["papers"] == 1
    assert stats["missing_pdf"] == 0 and stats["missing_md"] == 0
    assert stats["missing_images"] == 1
    assert stats["missing_assets"] >= 1
    assert stats["ok"] is False
    assert lib["image"]["asset_id"] in stats["missing_asset_ids"]
    assert any(e["code"] == "ASSET_MISSING" for e in stats["errors"])
    # the API still records its audit job
    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute(
            "SELECT detail FROM jobs WHERE kind='library_verify' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        assert row and "missing_images=1" in row[0]
    finally:
        con.close()
    img_path.write_bytes(img_saved)


# ------------------------------------------------------- restore

def test_restore_dry_run_pre_backup_wal_assets_and_guards(tmp_path, monkeypatch):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])
    pdf_path = Path(lib["pdf"]["origin_path"])
    pdf_saved = pdf_path.read_bytes()
    ext_path = Path(lib["ext"])
    ext_before = (ext_path.read_bytes(), ext_path.stat().st_mtime_ns)

    # corrupt current library state (title change + tampered managed file)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("UPDATE papers SET title='Changed in target' WHERE id=1")
        con.commit()
    finally:
        con.close()
    pdf_path.write_bytes(b"%PDF-1.4 tampered managed copy")

    # dry-run: verifies backup + plans, writes nothing
    backups_before_dry = len(list((root / "data" / "backups").iterdir()))
    h_before_dry = _sha(db_path)
    dr = maintenance.restore_backup(bk_dir, target_db=db_path, root=root,
                                    dry_run=True, cfg=cfg)
    assert dr["ok"] is True and dr["status"] == "dry_run"
    assert dr["assets_to_restore"] == 3
    assert _sha(db_path) == h_before_dry
    assert len(list((root / "data" / "backups").iterdir())) == backups_before_dry

    # produce a real non-empty WAL on the target (crashed writer style)
    code = (
        "import os, sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute(\"UPDATE papers SET notes='wal note' WHERE id=1\")\n"
        "c.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", code, str(db_path)], check=True)
    wal = Path(str(db_path) + "-wal")
    assert wal.is_file() and wal.stat().st_size > 0
    wal_size_before = wal.stat().st_size

    res = maintenance.restore_backup(bk_dir, target_db=db_path, root=root, cfg=cfg)
    assert res["ok"] is True and res["status"] == "completed", res
    assert res["restored_assets"] == 3
    assert res["post_verify"]["ok"] is True
    assert Path(res["report_path"]).is_file()
    # pre-restore backup is a new directory containing the (corrupt) current
    # state and WAL data; strict verification accurately reports its drift
    pre_dir = Path(res["pre_restore_backup_path"])
    assert pre_dir != bk_dir and (pre_dir / "manifest.json").is_file()
    pre_man = json.loads((pre_dir / "manifest.json").read_text(encoding="utf-8"))
    assert pre_man["label"] == "pre-restore" and pre_man["status"] == "completed"
    pre_vb = maintenance.verify_backup(pre_dir, cfg=cfg)
    assert pre_vb["ok"] is False
    pre_codes = {e["code"] for e in pre_vb["errors"]}
    assert "ASSET_DB_MISMATCH" in pre_codes
    assert "INDEX_METADATA_DRIFT" in pre_codes
    with sqlite3.connect(str(pre_dir / "database.db")) as con:
        assert con.execute("SELECT notes FROM papers WHERE id=1").fetchone()[0] == "wal note"
    # raw sidecars were preserved in the report diagnostics, never silently lost
    side = res["source_sidecars"]
    assert "-wal" in side and side["-wal"]["size"] > 0
    assert Path(side["-wal"]["saved_as"]).is_file()
    assert Path(side["-wal"]["saved_as"]).stat().st_size == wal_size_before
    # target restored from backup and verified; managed file restored, ext untouched
    assert _sha(pdf_path) == hashlib.sha256(pdf_saved).hexdigest()
    assert ext_path.read_bytes() == ext_before[0]
    assert ext_path.stat().st_mtime_ns == ext_before[1]
    assert maintenance.verify_library(db_path, root=root, cfg=cfg)["ok"] is True
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT title, notes FROM papers WHERE id=1").fetchone() == (
            "Paper One", "")
    finally:
        con.close()

    # tampered backup is rejected before touching target / creating backups
    bad_bk = tmp_path / "tampered-backup"
    shutil.copytree(bk_dir, bad_bk)
    bp = bad_bk / "database.db"
    bp.write_bytes(bp.read_bytes() + b"x")
    target2 = tmp_path / "restore-target2.db"
    count_before = len(list((root / "data" / "backups").iterdir()))
    rbad = maintenance.restore_backup(bad_bk, target_db=target2, root=root, cfg=cfg)
    assert rbad["ok"] is False and rbad["status"] == "failed"
    assert any(e["code"] == "BACKUP_TAMPERED" for e in rbad["errors"])
    assert not target2.exists()
    assert len(list((root / "data" / "backups").iterdir())) == count_before

    # locked target is refused without writes
    lock = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        lock.execute("BEGIN IMMEDIATE")
        h_locked = _sha(db_path)
        rlock = maintenance.restore_backup(bk_dir, target_db=db_path, root=root,
                                           cfg=cfg)
        assert rlock["ok"] is False and rlock["status"] == "refused"
        assert any(e["code"] == "TARGET_LOCKED" for e in rlock["errors"])
        assert _sha(db_path) == h_locked
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    assert len(list((root / "data" / "backups").iterdir())) == count_before

    # backup directory is read-only for pre-restore backups
    rro = maintenance.restore_backup(bk_dir, target_db=db_path, root=root,
                                     backup_parent=bk_dir / "nested", cfg=cfg)
    assert rro["ok"] is False and rro["status"] == "refused"
    assert any(e["code"] == "BACKUP_DIR_READ_ONLY" for e in rro["errors"])


# ------------------------------------------------------- real library guard

def test_real_library_guard_blocks_every_operation(tmp_path, monkeypatch):
    lib = _make_library(tmp_path, "libguard")
    bk = _backup(lib["root"], lib["db_path"], lib["cfg"])
    installed = tmp_path / "installed"
    (installed / "data").mkdir(parents=True)
    real_db = installed / "data" / "library5r.db"
    real_db.write_bytes(b"not touched")
    real_sha = _sha(real_db)
    monkeypatch.setattr(config_mod, "PACKAGE_ROOT", installed)
    monkeypatch.setattr(config_mod, "default_root", lambda: installed)
    # configured custom database.path must be protected too
    (installed / "config").mkdir()
    custom = installed / "data" / "custom_real.db"
    custom.write_bytes(b"custom untouched")
    (installed / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/custom_real.db"}}), encoding="utf-8")

    for target in (real_db, custom):
        for res in (
            maintenance.create_backup(target, root=installed, cfg=lib["cfg"]),
            maintenance.verify_library(target, root=installed, cfg=lib["cfg"]),
            maintenance.repair_library(target, root=installed, cfg=lib["cfg"]),
            maintenance.repair_library(target, root=installed, cfg=lib["cfg"],
                                       apply=True),
            maintenance.restore_backup(bk["backup_dir"], target_db=target,
                                       root=installed, cfg=lib["cfg"]),
        ):
            assert res["ok"] is False and res["status"] == "refused", res
            assert any(e["code"] == "REAL_LIBRARY_REFUSED"
                       for e in res["errors"])
    assert not (installed / "data" / "backups").exists()
    assert _sha(real_db) == real_sha
    assert custom.read_bytes() == b"custom untouched"
    assert not list(installed.glob("**/*-wal"))
    # verify_backup of a backup whose manifest points at the real library
    fake_bk = tmp_path / "fake-manifest-bk"
    shutil.copytree(Path(bk["backup_dir"]), fake_bk)
    mp = fake_bk / "manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man["source_db"] = str(real_db)
    mp.write_text(json.dumps(man), encoding="utf-8")
    vb = maintenance.verify_backup(fake_bk, cfg=lib["cfg"])
    assert vb["ok"] is False and vb["status"] == "refused"


# ------------------------------------------------------- repair

def test_repair_dry_run_apply_idempotent_and_tampered_asset(tmp_path):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    md_path = Path(lib["md"]["origin_path"])
    md_saved = md_path.read_bytes()
    asset_files = [Path(x["origin_path"]) for x in (lib["pdf"], lib["md"], lib["image"])]

    # corrupt derived state only (FTS metadata/body, statuses, orphan row)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("UPDATE papers_fts SET title='Broken title', md_body='broken body'")
        con.execute("UPDATE papers_fts3 SET body='broken fts3'")
        con.execute("UPDATE paper_index_status SET metadata_status='stale', "
                    "body_status='stale'")
        con.execute("UPDATE asset_index_state SET state='stale' WHERE asset_id=?",
                    (lib["md"]["asset_id"],))
        con.execute("INSERT INTO papers_fts(papers_id, title, journal, abstract, "
                    "authors_text, keywords, notes, md_body) VALUES(999,'orphan',"
                    "'','','','','','')")
        con.commit()
    finally:
        con.close()
    h_before = _sha(db_path)
    backups_dir = root / "data" / "backups"
    if backups_dir.exists():
        shutil.rmtree(backups_dir)
    dry = maintenance.repair_library(db_path, root=root, cfg=cfg)
    assert dry["ok"] is True and dry["status"] == "dry_run"
    assert dry["dry_run"] is True
    assert dry["planned"]["metadata"] >= 1 and dry["planned"]["body"] >= 1
    assert dry["planned"]["assets"] >= 1 and dry["planned"]["orphans"] >= 1
    assert dry["fixed"] == {"metadata": 0, "body": 0, "assets": 0, "orphans": 0}
    assert _sha(db_path) == h_before
    assert not backups_dir.exists()
    assert not list((root / "data").glob("*.db-wal"))

    counts_before = None
    with sqlite3.connect(str(db_path)) as con:
        counts_before = {
            "assets": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "links": con.execute("SELECT COUNT(*) FROM paper_assets").fetchone()[0],
            "legacy": con.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0],
            "origins": con.execute("SELECT COUNT(*) FROM asset_origins").fetchone()[0],
            "components": con.execute("SELECT COUNT(*) FROM asset_components").fetchone()[0],
        }
    files_before = {p: (_sha(p), p.stat().st_mtime_ns) for p in asset_files}
    app = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert app["ok"] is True and app["status"] == "completed", app
    assert app["backup"]["ok"] is True
    pre = Path(app["backup"]["backup_dir"])
    assert json.loads((pre / "manifest.json").read_text(encoding="utf-8"))["label"] == "pre-repair"
    # pre-repair backup preserves the corrupt derived state; strict backup
    # verification reports that drift instead of silently passing it
    pre_vb = maintenance.verify_backup(pre, cfg=cfg)
    assert pre_vb["ok"] is False
    pre_codes = {e["code"] for e in pre_vb["errors"]}
    assert pre_codes & {"INDEX_METADATA_DRIFT", "INDEX_BODY_DRIFT",
                        "INDEX_FTS3_DRIFT", "FTS_ORPHAN"}
    assert app["fixed"]["metadata"] >= 1 and app["fixed"]["body"] >= 1
    assert app["fixed"]["assets"] >= 1 and app["fixed"]["orphans"] >= 1
    assert app["after"]["error_count"] == 0
    assert maintenance.verify_library(db_path, root=root, cfg=cfg)["ok"] is True
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT title, md_body FROM papers_fts WHERE papers_id=1"
                           ).fetchone()[0] == "Paper One"
        assert "fullTextMarker" in con.execute(
            "SELECT md_body FROM papers_fts WHERE papers_id=1").fetchone()[0]
        st = con.execute("SELECT metadata_status, body_status FROM paper_index_status "
                         "WHERE paper_id=1").fetchone()
        assert st == ("indexed", "indexed")
        assert con.execute("SELECT state FROM asset_index_state WHERE asset_id=?",
                           (lib["md"]["asset_id"],)).fetchone()[0] == "indexed"
        counts_after = {
            "assets": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "links": con.execute("SELECT COUNT(*) FROM paper_assets").fetchone()[0],
            "legacy": con.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0],
            "origins": con.execute("SELECT COUNT(*) FROM asset_origins").fetchone()[0],
            "components": con.execute("SELECT COUNT(*) FROM asset_components").fetchone()[0],
        }
        assert counts_after == counts_before
    finally:
        con.close()
    for p, (sha, mt) in files_before.items():
        assert _sha(p) == sha and p.stat().st_mtime_ns == mt
    assert db_path.exists()
    # second apply: zero derived changes
    app2 = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert app2["ok"] is True and app2["status"] == "completed"
    assert app2["fixed"] == {"metadata": 0, "body": 0, "assets": 0, "orphans": 0}
    assert app2["unchanged"] >= 1

    # tampered md bytes: repair marks asset missing/error, preserves old body,
    # never rewrites/deletes files; second apply zero changes
    md_path.write_bytes(b"# Tampered\n\nshould not index")
    tampered_bytes = md_path.read_bytes()
    tapp = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert tapp["status"] == "partial" and tapp["ok"] is False
    con = sqlite3.connect(str(db_path))
    try:
        assert con.execute("SELECT status FROM assets WHERE asset_id=?",
                           (lib["md"]["asset_id"],)).fetchone()[0] == "error"
        assert con.execute("SELECT state FROM asset_index_state WHERE asset_id=?",
                           (lib["md"]["asset_id"],)).fetchone()[0] == "error"
        assert con.execute("SELECT body_status FROM paper_index_status WHERE paper_id=1"
                           ).fetchone()[0] == "error"
        body_after_fail = con.execute(
            "SELECT md_body FROM papers_fts WHERE papers_id=1").fetchone()[0]
        assert "fullTextMarker" in body_after_fail      # previous body preserved
    finally:
        con.close()
    assert md_path.read_bytes() == tampered_bytes
    assert all(p.exists() for p in asset_files)
    # restoring the exact bytes converges back to a clean verified index
    md_path.write_bytes(md_saved)
    rapp = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert rapp["ok"] is True and rapp["status"] == "completed", rapp
    assert maintenance.verify_library(db_path, root=root, cfg=cfg)["ok"] is True
    rapp2 = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert rapp2["ok"] is True and rapp2["fixed"]["body"] == 0


def test_repair_refuses_v1_and_bad_fts_schema(tmp_path):
    # v1 database: refused, no backup dir created
    root1 = tmp_path / "v1root"
    (root1 / "data").mkdir(parents=True)
    v1_path = root1 / "data" / "library.db"
    from lithub.migrations import create_v1_database
    db = open_test_db(create_v1_database(v1_path))
    pid, _ = db.upsert_paper("P1", import_root="scan")
    db.set_field(pid, "title", "V1", "manual", 1.0)
    db.close()
    for apply in (False, True):
        r = maintenance.repair_library(v1_path, root=root1, apply=apply)
        assert r["ok"] is False and r["status"] == "refused"
        assert any(e["code"] == "NOT_SCHEMA_V2" for e in r["errors"])
    assert not (root1 / "data" / "backups").exists()

    # v2 database with incompatible FTS tables is refused without dropping them
    lib = _make_library(tmp_path, "libbadfts")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    con = sqlite3.connect(str(db_path))
    con.execute("DROP TABLE papers_fts")
    con.execute("CREATE TABLE papers_fts(papers_id INTEGER, title TEXT)")
    con.commit()
    con.close()
    shutil.rmtree(root / "data" / "backups", ignore_errors=True)
    r = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert r["ok"] is False and r["status"] == "refused"
    assert any(e["code"] == "FTS_SCHEMA_INVALID" for e in r["errors"])
    assert not (root / "data" / "backups").exists()
    con = sqlite3.connect(str(db_path))
    try:
        cols = {x[1] for x in con.execute("PRAGMA table_info(papers_fts)")}
        assert cols == {"papers_id", "title"}       # not dropped/recreated
    finally:
        con.close()


def test_create_backup_refuses_nested_path_inside_existing_backup(tmp_path):
    lib = _make_library(tmp_path)
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])
    before = sorted(str(p.relative_to(bk_dir)) for p in bk_dir.rglob("*"))
    for nested in (bk_dir / "nested", bk_dir / "a" / "b"):
        res = maintenance.create_backup(
            db_path, root=root, cfg=cfg, backup_dir=nested)
        assert res["ok"] is False and res["status"] == "refused", res
        assert any(e["code"] == "BACKUP_DIR_READ_ONLY"
                   for e in res["errors"])
        assert not nested.exists()
    mig_dir = Path(lib["migration"]["backup_path"]).parent
    res2 = maintenance.create_backup(
        db_path, root=root, cfg=cfg, backup_dir=mig_dir / "nested")
    assert res2["ok"] is False and res2["status"] == "refused"
    assert not (mig_dir / "nested").exists()
    after = sorted(str(p.relative_to(bk_dir)) for p in bk_dir.rglob("*"))
    assert after == before


def test_verify_backup_rejects_logically_inconsistent_sources(tmp_path):
    # (a) managed asset bytes differ from DB sha/size in the source
    lib = _make_library(tmp_path, "libasset")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    pdf_path = Path(lib["pdf"]["origin_path"])
    saved = pdf_path.read_bytes()
    pdf_path.write_bytes(b"%PDF-1.4 tampered different bytes")
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg)
    assert bk["ok"] is True and bk["status"] == "completed"
    man = json.loads(Path(bk["manifest_path"]).read_text(encoding="utf-8"))
    assert man["warnings"]
    inv_rows = [json.loads(l) for l in
                (Path(bk["backup_dir"]) / "assets-manifest.jsonl").read_text(
                    encoding="utf-8").splitlines() if l]
    assert any(r.get("matches_db") is False for r in inv_rows)
    vb = maintenance.verify_backup(bk["backup_dir"], cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "ASSET_DB_MISMATCH" in codes
    assert "MANIFEST_LOGICAL_WARNING" in codes
    assert codes & {"ASSET_SHA_MISMATCH", "ASSET_SIZE_MISMATCH"}
    assert vb["logical"]["ok"] is False
    target = tmp_path / "restore-from-bad.db"
    rr = maintenance.restore_backup(bk["backup_dir"], target_db=target,
                                    root=root, cfg=cfg)
    assert rr["ok"] is False and not target.exists()
    pdf_path.write_bytes(saved)

    # (b) FTS rows drifted in the source
    lib = _make_library(tmp_path, "libfts")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("UPDATE papers_fts SET title='Drift Title', "
                    "md_body='drifted body'")
        con.commit()
    finally:
        con.close()
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg)
    assert bk["ok"] is True
    vb = maintenance.verify_backup(bk["backup_dir"], cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "INDEX_METADATA_DRIFT" in codes
    assert "INDEX_BODY_DRIFT" in codes
    target = tmp_path / "restore-from-fts-bad.db"
    rr = maintenance.restore_backup(bk["backup_dir"], target_db=target,
                                    root=root, cfg=cfg)
    assert rr["ok"] is False and not target.exists()

    # (c) files view replaced and read-only triggers gone
    lib = _make_library(tmp_path, "libview")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("DROP VIEW files")
        con.execute("CREATE VIEW files AS SELECT * FROM files_legacy")
        con.commit()
    finally:
        con.close()
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg)
    assert bk["ok"] is True
    vb = maintenance.verify_backup(bk["backup_dir"], cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "FILES_VIEW_DRIFT" in codes
    assert "READONLY_TRIGGER_MISSING" in codes

    # (d) asset_index_state inconsistent with assets.sha256
    lib = _make_library(tmp_path, "libindex")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("UPDATE asset_index_state SET state='indexed', "
                    "indexed_sha256=? WHERE asset_id=?",
                    ("0" * 64, lib["md"]["asset_id"]))
        con.commit()
    finally:
        con.close()
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg)
    assert bk["ok"] is True
    vb = maintenance.verify_backup(bk["backup_dir"], cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "ASSET_INDEX_SHA_MISMATCH" in codes


def test_verify_backup_requires_manifest_fields_and_inventory_coverage(tmp_path):
    lib = _make_library(tmp_path, "libmanifest")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])

    def variant(tag, mutate):
        d = tmp_path / f"bkvar-{tag}"
        shutil.copytree(bk_dir, d)
        mp = d / "manifest.json"
        man = json.loads(mp.read_text(encoding="utf-8"))
        mutate(man, d)
        mp.write_text(json.dumps(man, ensure_ascii=False, indent=2,
                                 sort_keys=True), encoding="utf-8")
        rp = d / "report.json"
        rep = json.loads(rp.read_text(encoding="utf-8"))
        rep["manifest_sha256"] = hashlib.sha256(mp.read_bytes()).hexdigest()
        rp.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        return d

    # missing inventory_file
    d = variant("noinvfield",
                lambda m, _d: m["assets"].pop("inventory_file"))
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "INVENTORY_FIELD_MISSING" in codes

    # all required v2 manifest fields missing
    missing_fields = [
        "product_version", "config_schema_version", "db_schema_version",
        "backup_sha256", "backup_size", "counts", "digests",
        "papers_rows_sha256", "assets_rows_sha256",
    ]

    def drop_fields(m, _d):
        for f in missing_fields:
            m.pop(f, None)
    d = variant("missingfields", drop_fields)
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    error_fields = {e.get("field") for e in vb["errors"]
                    if e.get("field")}
    assert set(missing_fields) <= error_fields
    assert any(e["code"] in ("MANIFEST_FIELD_MISSING",
                             "MANIFEST_FIELD_INVALID")
               for e in vb["errors"])

    # assets object missing entirely
    d = variant("noassets", lambda m, _d: m.pop("assets"))
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e.get("field") == "assets" and
               e["code"] in ("MANIFEST_FIELD_MISSING",
                             "MANIFEST_FIELD_INVALID")
               for e in vb["errors"])

    # included=false must fail (assets not restorable)
    d = variant("notincluded",
                lambda m, _d: m["assets"].__setitem__("included", False))
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "ASSETS_NOT_INCLUDED" for e in vb["errors"])

    # inventory_file path traversal must be rejected and not read
    outside = tmp_path / "outside-inventory.jsonl"
    outside.write_bytes((bk_dir / "assets-manifest.jsonl").read_bytes())

    def traversal(m, _d):
        m["assets"]["inventory_file"] = "../outside-inventory.jsonl"
        m["assets"]["inventory_sha256"] = hashlib.sha256(
            outside.read_bytes()).hexdigest()
    d = variant("traversal", traversal)
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "INVENTORY_PATH_UNSAFE" for e in vb["errors"])

    # inventory missing one asset row (even with updated inventory hash)
    d = tmp_path / "bkvar-coverage"
    shutil.copytree(bk_dir, d)
    inv_path = d / "assets-manifest.jsonl"
    lines = [l for l in inv_path.read_text(encoding="utf-8").splitlines()
             if l.strip()]
    lines.pop(0)
    new_data = ("\n".join(lines) + "\n").encode("utf-8")
    inv_path.write_bytes(new_data)
    mp = d / "manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man["assets"]["inventory_sha256"] = hashlib.sha256(new_data).hexdigest()
    man["assets"]["entries"] = len(lines)
    mp.write_text(json.dumps(man, ensure_ascii=False, indent=2,
                             sort_keys=True), encoding="utf-8")
    rp = d / "report.json"
    rep = json.loads(rp.read_text(encoding="utf-8"))
    rep["manifest_sha256"] = hashlib.sha256(mp.read_bytes()).hexdigest()
    rp.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "INVENTORY_COVERAGE_MISMATCH"
               for e in vb["errors"])

    # logical warning recorded in manifest is treated as failure
    d = variant(
        "logwarning",
        lambda m, _d: m.__setitem__(
            "warnings", ["asset a: disk bytes differ from DB sha/size"]))
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "MANIFEST_LOGICAL_WARNING"
               for e in vb["errors"])


def _make_v1_library(tmp_path):
    from lithub.db import Database
    root = tmp_path / "libv1"
    (root / "data" / "library").mkdir(parents=True)
    db_path = root / "data" / "library.db"
    from lithub.migrations import create_v1_database
    db = open_test_db(create_v1_database(db_path))
    pid, _ = db.upsert_paper("V1Paper", import_root="scan")
    db.set_field(pid, "title", "V1 Paper", "manual", 1.0)
    pdf = root / "data" / "library" / "V1 Paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 v1 managed copy " + b"v" * 32)
    db.upsert_file(pid, "pdf", pdf, pdf.name, _sha(pdf),
                   pdf.stat().st_size, "")
    db.set_status(pid, pdf_status="available")
    db.close()
    return root, db_path, Config.load(root), pdf


def test_v1_backup_verify_and_restore(tmp_path):
    root, db_path, cfg, pdf = _make_v1_library(tmp_path)
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg,
                                   label="v1-manual")
    assert bk["ok"] is True and bk["status"] == "completed", bk
    man = json.loads(Path(bk["manifest_path"]).read_text(encoding="utf-8"))
    assert man["db_schema_version"] == 1
    assert man["assets"]["record_type"] == "v1_legacy_files"
    with sqlite3.connect(str(db_path)) as con:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "1"
    vb = maintenance.verify_backup(bk["backup_dir"], cfg=cfg)
    assert vb["ok"] is True and vb["errors"] == [], vb
    # restore into a fresh root (source root untouched)
    new_root = tmp_path / "restored-v1-root"
    target = new_root / "data" / "library.db"
    target.parent.mkdir(parents=True)
    rr = maintenance.restore_backup(bk["backup_dir"], target_db=target,
                                    root=new_root, cfg=cfg)
    assert rr["ok"] is True and rr["status"] == "completed", rr
    assert rr["post_verify"]["ok"] is True
    assert target.is_file()
    restored_pdf = new_root / "data" / "library" / "V1 Paper.pdf"
    assert restored_pdf.is_file() and restored_pdf.read_bytes() == pdf.read_bytes()
    con = sqlite3.connect(str(target))
    try:
        assert con.execute("SELECT value FROM meta WHERE key='schema_version'"
                           ).fetchone()[0] == "1"
        assert con.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
        assert con.execute("SELECT title FROM papers").fetchone()[0] == "V1 Paper"
    finally:
        con.close()


def test_restore_refuses_target_inside_backup_dir(tmp_path):
    lib = _make_library(tmp_path, "libro")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])
    bk_db = bk_dir / "database.db"
    before_sha = _sha(bk_db)
    before_mtime = bk_db.stat().st_mtime_ns
    parent_before = sorted(p.name for p in bk_dir.parent.iterdir())
    r = maintenance.restore_backup(bk_dir, target_db=bk_db, root=root, cfg=cfg)
    assert r["ok"] is False and r["status"] == "refused"
    assert any(e["code"] == "TARGET_INSIDE_BACKUP_DIR" for e in r["errors"])
    assert _sha(bk_db) == before_sha
    assert bk_db.stat().st_mtime_ns == before_mtime
    assert sorted(p.name for p in bk_dir.parent.iterdir()) == parent_before
    # target inside a second existing backup directory is also refused
    bk2 = _backup(root, db_path, cfg)
    bk2_dir = Path(bk2["backup_dir"])
    bk2_db = bk2_dir / "database.db"
    sha2 = _sha(bk2_db)
    r2 = maintenance.restore_backup(bk_dir, target_db=bk2_db, root=root, cfg=cfg)
    assert r2["ok"] is False and r2["status"] == "refused"
    assert any(e["code"] == "TARGET_INSIDE_BACKUP_DIR" for e in r2["errors"])
    assert _sha(bk2_db) == sha2


def test_create_backup_with_wal_source_never_modifies_sidecars(tmp_path):
    lib = _make_library(tmp_path, "libwal")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    code = (
        "import os, sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "c.execute('PRAGMA journal_mode=WAL')\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute(\"UPDATE papers SET notes='wal note' WHERE id=1\")\n"
        "c.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", code, str(db_path)], check=True)
    files = [db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")]
    assert all(p.is_file() for p in files)
    before = {p: (hashlib.sha256(p.read_bytes()).hexdigest(),
                  p.stat().st_size, p.stat().st_mtime_ns) for p in files}
    bk = maintenance.create_backup(db_path, root=root, cfg=cfg)
    assert bk["ok"] is True and bk["status"] == "completed", bk
    after = {p: (hashlib.sha256(p.read_bytes()).hexdigest(),
                 p.stat().st_size, p.stat().st_mtime_ns) for p in files}
    assert after == before
    # backup captured the WAL update
    con = sqlite3.connect(str(Path(bk["backup_dir"]) / "database.db"))
    try:
        assert con.execute("SELECT notes FROM papers WHERE id=1").fetchone()[0] == "wal note"
    finally:
        con.close()


def test_verify_backup_rejects_report_and_assets_summary_tampering(tmp_path):
    lib = _make_library(tmp_path, "librep")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    bk_dir = Path(bk["backup_dir"])

    def copy_var(tag):
        d = tmp_path / f"bkrep-{tag}"
        shutil.copytree(bk_dir, d)
        return d

    # report.json without manifest_sha256 must fail
    d = copy_var("nosha")
    rp = d / "report.json"
    rep = json.loads(rp.read_text(encoding="utf-8"))
    rep.pop("manifest_sha256", None)
    rp.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    assert any(e["code"] == "REPORT_MANIFEST_MISSING" for e in vb["errors"])

    # manifest.assets copied/total_bytes/by_kind must match inventory
    d = copy_var("assetsummary")
    mp = d / "manifest.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    man["assets"]["copied"] = 0
    man["assets"]["total_bytes"] = 1
    man["assets"]["by_kind"] = {"pdf": 999}
    mp.write_text(json.dumps(man, ensure_ascii=False, indent=2,
                             sort_keys=True), encoding="utf-8")
    rp = d / "report.json"
    rep = json.loads(rp.read_text(encoding="utf-8"))
    rep["manifest_sha256"] = hashlib.sha256(mp.read_bytes()).hexdigest()
    rp.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    vb = maintenance.verify_backup(d, cfg=cfg)
    assert vb["ok"] is False
    summary_codes = [e for e in vb["errors"]
                     if e["code"] == "ASSETS_SUMMARY_MISMATCH"]
    assert {e.get("field") for e in summary_codes} >= {
        "assets.copied", "assets.total_bytes", "assets.by_kind"}


def test_verify_library_detects_paper_index_digest_drift(tmp_path):
    lib = _make_library(tmp_path, "libdigest")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("UPDATE paper_index_status SET body_sha256='deadbeef', "
                    "body_chars=123, body_source_key='bogus'")
        con.commit()
    finally:
        con.close()
    vb = maintenance.verify_library(db_path, root=root, cfg=cfg)
    assert vb["ok"] is False
    codes = {e["code"] for e in vb["errors"]}
    assert "INDEX_BODY_SHA_DRIFT" in codes
    assert "INDEX_BODY_CHARS_DRIFT" in codes
    assert "INDEX_BODY_SOURCE_KEY_DRIFT" in codes
    dry = maintenance.repair_library(db_path, root=root, cfg=cfg)
    assert dry["ok"] is True and dry["planned"]["body"] >= 1
    rep = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert rep["ok"] is True and rep["status"] == "completed", rep
    assert rep["fixed"]["body"] >= 1
    assert maintenance.verify_library(db_path, root=root, cfg=cfg)["ok"] is True
    rep2 = maintenance.repair_library(db_path, root=root, cfg=cfg, apply=True)
    assert rep2["ok"] is True and rep2["fixed"]["body"] == 0


def test_restore_cross_root_with_missing_external_succeeds_and_post_failure_rolls_back(
        tmp_path, monkeypatch):
    lib = _make_library(tmp_path, "libext")
    root, db_path, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db_path, cfg)
    ext = Path(lib["ext"])
    assert ext.is_file()
    ext.unlink()
    new_root = tmp_path / "xroot"
    target = new_root / "data" / "library.db"
    target.parent.mkdir(parents=True)
    rr = maintenance.restore_backup(bk["backup_dir"], target_db=target,
                                    root=new_root, cfg=cfg)
    assert rr["ok"] is True and rr["status"] == "completed", rr
    assert rr["post_verify"]["ok"] is True
    assert target.is_file()
    assert (new_root / "data" / "library" /
            f"{lib['pdf']['asset_id']}.pdf").is_file()
    assert not ext.exists()

    # post-restore failure must roll back target DB/assets instead of leaving
    # a half-written restored state
    lib2 = _make_library(tmp_path, "librollback")
    root2, db2, cfg2 = lib2["root"], lib2["db_path"], lib2["cfg"]
    bk2 = _backup(root2, db2, cfg2)
    db = open_test_db(db2)
    try:
        db.set_field(lib2["pid"], "title", "Before Restore Failure",
                     "manual", 1.0)
        db.reindex_fts(lib2["pid"])
    finally:
        db.close()
    asset_paths = [Path(lib2["pdf"]["origin_path"]),
                   Path(lib2["md"]["origin_path"]),
                   Path(lib2["image"]["origin_path"])]
    asset_before = {p: p.read_bytes() for p in asset_paths}

    def fake_verify(*args, **kwargs):
        return {"ok": False, "status": "failed",
                "errors": [{"code": "INJECTED_POST_FAILURE", "message": "injected"}],
                "warnings": [], "digests": {}}
    monkeypatch.setattr(maintenance, "verify_library", fake_verify)
    rf = maintenance.restore_backup(bk2["backup_dir"], target_db=db2,
                                    root=root2, cfg=cfg2)
    assert rf["ok"] is False and rf["status"] == "failed"
    assert rf.get("rolled_back") is True
    assert any(e["code"] == "POST_RESTORE_VERIFY_FAILED"
               for e in rf["errors"])
    # old DB content and managed assets are back
    check = sqlite3.connect(str(db2))
    try:
        assert check.execute("SELECT title FROM papers WHERE id=?",
                             (lib2["pid"],)).fetchone()[0] == \
            "Before Restore Failure"
    finally:
        check.close()
    assert {p: p.read_bytes() for p in asset_paths} == asset_before


def test_adopt_and_restore_to_new_without_old_source(tmp_path):
    from lithub.auth import owner
    from lithub.managed_v2 import migrate_paper

    lib = _make_library(tmp_path, "adopt")
    old, cfg = lib["root"], lib["cfg"]
    source = tmp_path / "source"
    (source / "images").mkdir(parents=True)
    md = source / "main.md"
    md.write_text("# Adopted source\n\n![](images/figure.png)", encoding="utf-8")
    img = source / "images" / "figure.png"
    img.write_bytes(b"figure bytes")
    db = open_test_db(lib["db_path"])
    try:
        store = AssetStore(cfg, db)
        pid, _ = db.upsert_paper("source-paper", import_root=str(source))
        md_record = store.observe_file(paper_id=pid, path=md, kind="md",
                                       rel_path="main.md", idempotency_key="adopt-md")
        img_record = store.observe_file(paper_id=pid, path=img, kind="image",
                                        rel_path="images/figure.png", idempotency_key="adopt-img")
        old_owner, status = owner.ensure_owner_credentials(cfg, db)
        assert status["ok"], status
        assert maintenance.external_assets(db, cfg=cfg)["total"] == 3
        copied = migrate_paper(cfg, db, pid)
        assert copied["md"] == "copied"
        assert copied["images_copied"] == 1
        assert migrate_paper(cfg, db, pid)["md"] == "skipped_same"
        assert maintenance.external_assets(db, cfg=cfg)["total"] == 1
        shutil.rmtree(source)
        assert store.resolve_asset_path(img_record["asset_id"]).read_bytes() == b"figure bytes"
    finally:
        db.close()

    backup = _backup(old, lib["db_path"], cfg)
    independent_backup = tmp_path / "transfer"
    shutil.copytree(backup["backup_dir"], independent_backup)
    shutil.rmtree(old)
    lib["ext"].unlink()
    new = tmp_path / "new"
    new.mkdir()
    result = maintenance.restore_to_new(independent_backup, new)
    assert result["ok"], result
    assert result["external_not_copied"] == [lib["ext_asset"]]
    db = open_test_db(result["db_path"])
    try:
        cfg = Config.load(new)
        store = AssetStore(cfg, db)
        assert store.resolve_asset_path(md_record["asset_id"]).read_bytes().startswith(b"# Adopted")
        assert store.resolve_asset_path(img_record["asset_id"]).read_bytes() == b"figure bytes"
        new_owner, status = owner.ensure_owner_credentials(cfg, db)
        assert status["ok"], status
        assert old_owner.client_id("desktop_owner") != new_owner.client_id("desktop_owner")
        assert db._conn.execute("SELECT revoked_at FROM api_clients WHERE client_id=?",
                                (old_owner.client_id("desktop_owner"),)).fetchone()[0]
    finally:
        db.close()


def test_external_relocate_and_new_restore_failure_keep_paths(tmp_path, monkeypatch):
    lib = _make_library(tmp_path, "relocate")
    original = lib["ext"]
    relocated = tmp_path / "new-external"
    relocated.mkdir()
    moved = relocated / original.name
    original.rename(moved)
    db = open_test_db(lib["db_path"])
    try:
        cfg = lib["cfg"]
        assert maintenance.external_assets(db, cfg=cfg)["missing"] == 1
        preview = maintenance.relocate_external_assets(db, tmp_path, relocated, cfg=cfg)
        assert preview["ok"] and preview["planned"] == 1 and preview["relocated"] == 0
        assert maintenance.external_assets(db, cfg=cfg)["missing"] == 1
        update = maintenance.relocate_external_assets(db, tmp_path, relocated, cfg=cfg, dry_run=False)
        assert update["ok"] and update["relocated"] == 1
        assert maintenance.external_assets(db, cfg=cfg)["items"][0]["path"] == str(moved)
    finally:
        db.close()
    backup = _backup(lib["root"], lib["db_path"], lib["cfg"])
    target = tmp_path / "empty"
    target.mkdir()

    def fail_credentials(*args):
        raise OSError("injected credential failure")

    monkeypatch.setattr(maintenance, "_new_restore_credentials", fail_credentials)
    failure = maintenance.restore_to_new(backup["backup_dir"], target)
    assert not failure["ok"] and failure["errors"]
    assert list(target.iterdir()) == []
    assert not list(tmp_path.glob(".lithub-restore-*"))
