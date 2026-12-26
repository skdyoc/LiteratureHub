"""Cross-entry acceptance tests use public startup and brand-new libraries."""
from pathlib import Path

import pytest

from lithub import desktop, maintenance
from lithub.core import libraries
from lithub.core.bootstrap import bootstrap, BootstrapError
from lithub.migrations import create_v1_database
from lithub.services import papers


def test_library_profile_and_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = libraries.prepare(tmp_path / "user-library", manage="reference")
    libraries.remember(root)
    assert libraries.selected() == root
    ctx = bootstrap(root)
    try:
        assert ctx.db.is_v2 and ctx.owner
        assert ctx.cfg.get("app.manage_files") == "reference"
        assert ctx.cfg.resolve_data_path("secrets/service.txt").is_relative_to(libraries.home())
        assert not (root / "secrets").exists()
        assert not (root / "config").exists()
        identity = ctx.owner.client_id("desktop_owner")
        info = {"status": "ok", "service": "LiteratureHub", "protocol": "1",
                "boot_id": ctx.boot_id, "root_key": libraries.path_key(root),
                "db_key": libraries.path_key(ctx.db_path)}
        monkeypatch.setattr(desktop, "service_info", lambda base: info)
        assert desktop._service_identity_matches("test", root)
        for key in ("protocol", "boot_id", "root_key", "db_key"):
            original, info[key] = info[key], "wrong"
            assert not desktop._service_identity_matches("test", root)
            info[key] = original
    finally:
        ctx.close()
    libraries.forget_selection()
    assert libraries.selected() is None
    again = bootstrap(root)
    try:
        assert identity == again.owner.client_id("desktop_owner")
    finally:
        again.close()


def test_legacy_needs_explicit_upgrade(tmp_path):
    root = tmp_path / "old"
    (root / "data").mkdir(parents=True)
    path = create_v1_database(root / "data" / "library.db")
    contents = path.read_bytes()
    with pytest.raises(BootstrapError, match="升级"):
        bootstrap(root)
    assert path.read_bytes() == contents and not (root / "secrets").exists()
    result = libraries.upgrade(root)
    assert result["ok"] and not result["needs_migration"], result
    assert list((root / "backups").rglob("*.db"))
    ctx = bootstrap(root)
    try:
        assert ctx.db.is_v2
    finally:
        ctx.close()


def test_revision_provenance_and_atomicity(db, monkeypatch):
    pid = db.upsert_paper("demo")[0]
    db.set_field(pid, "title", "Original", "crossref", 0.8)
    old = papers.get_paper(None, db, pid)
    saved = papers.edit_paper(db, pid, dict(title="Original", doi="", notes="notes",
                                             expected_revision=old["revision"]))
    assert saved["changed"] == {"notes": "notes"}
    assert {r["field"]:r["source"] for r in db.provenance(pid)} == {
            "title": "crossref", "notes": "manual"}
    with pytest.raises(papers.PaperConflict):
        papers.edit_paper(db, pid, {"expected_revision": old["revision"], "notes": "stale"})
    def fail(*args):
        raise OSError("injected late error")
    monkeypatch.setattr(db, "reindex_fts", fail)
    with pytest.raises(OSError):
        papers.edit_paper(db, pid, {"title": "Changed", "notes": "Oops"})
    after = db.paper_row(pid)
    assert (after["title"], after["notes"]) == ("Original", "notes")


def test_failed_rollback_is_reported(tmp_path, monkeypatch):
    from test_maintenance import _make_library, _backup
    lib = _make_library(tmp_path, "rollback")
    root, db, cfg = lib["root"], lib["db_path"], lib["cfg"]
    bk = _backup(root, db, cfg)
    copy = maintenance._copy_file
    def fail_rollback(src, dst):
        if Path(dst).name.startswith(".rollback-"):
            raise PermissionError("locked")
        return copy(src, dst)
    monkeypatch.setattr(maintenance, "_copy_file", fail_rollback)
    monkeypatch.setattr(maintenance, "verify_library", lambda *a, **k: {
        "ok": False, "errors": [], "warnings": [], "digests": {}})
    result = maintenance.restore_backup(bk["backup_dir"], target_db=db, root=root, cfg=cfg)
    assert not result["ok"] and not result["rolled_back"]
    assert result["rollback_errors"][0]["code"] == "RESTORE_ROLLBACK_FAILED"


def test_installed_library_data_paths_are_protected(tmp_path, monkeypatch):
    import sys
    from lithub.core import bootstrap as boot
    from lithub.migrations.v1_to_v2 import _is_real_library
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    program = tmp_path / "bin"
    program.mkdir()
    (program / "installed.flag").touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(program / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(program / "LiteratureHub.exe"))
    root = libraries.prepare(tmp_path / "library", manage="copy")
    libraries.remember(root)
    assert boot._protected_real_root(root)
    assert boot._protected_real_library(root / "data" / "library.db")
    assert _is_real_library(root / "data" / "library.db")
    custom = tmp_path / "custom.db"
    libraries._write(libraries.profile(root) / "config" / "config.local.json",
                     {"database": {"path": str(custom)}})
    assert boot._protected_real_library(custom) and _is_real_library(custom)
    assert not custom.exists() and not (root / "data").exists()
