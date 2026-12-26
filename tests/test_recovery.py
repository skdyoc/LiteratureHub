"""End-to-end copy recovery tests. No project data, network or live providers."""
from pathlib import Path
import hashlib
import json

import pytest

from lithub import cli
from lithub.core import libraries
from lithub.core.bootstrap import bootstrap
from lithub.core.lock import acquire_write_lease
from lithub.migrations import recovery
from test_migrations import _seed_v1


@pytest.fixture()
def old(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    src = tmp_path / "old"
    db, _ = _seed_v1(src)
    return src, db, tmp_path / "新 文献库"


def snapshot(root):
    return {f.relative_to(root): (hashlib.sha256(f.read_bytes()).hexdigest(), f.stat().st_mtime_ns)
            for f in root.rglob("*") if f.is_file()}


def test_preview_copy_and_reopen(old, monkeypatch):
    src, db, dst = old
    original = snapshot(src)
    exists = recovery.mig._file_exists
    def no_external(p):
        assert "external" not in Path(p).parts, p
        return exists(p)
    monkeypatch.setattr(recovery.mig, "_file_exists", no_external)
    plan = recovery.recover_copy(src, dst)
    assert plan["ok"] and plan["external"] and not plan["issues"], plan
    assert not dst.exists()
    out = recovery.recover_copy(src, dst, apply=True, plan_id=plan["plan_id"])
    assert out["ok"] and out["papers"] == 4, out
    assert original == snapshot(src)
    assert libraries.selected() is None
    assert (dst / "recovery.json").is_file()
    ctx = bootstrap(dst)
    try:
        assert ctx.db.is_v2 and ctx.owner
        conn = ctx.db._conn
        assert conn.execute("select count(*) from files").fetchone()[0] == plan["files"]
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        for rel, in conn.execute("select storage_rel from assets where status='available'"):
            assert (dst / rel).is_file()
        assert conn.execute("select count(*) from assets where origin_path like '%external%'"
                            " and status='missing'").fetchone()[0] >= 1
        for path, in conn.execute("select backup_path from schema_migrations"):
            assert Path(path).is_file()
        for path in (dst / "backups").rglob("*.json"):
            assert ".lh-copy-" not in path.read_text(encoding="utf8")
        report, meta = conn.execute("SELECT report_json,manifest_path FROM schema_migrations").fetchone()
        assert ".lh-copy-" not in report
        assert Path(meta).is_file()
        assert conn.execute("SELECT value FROM meta WHERE key='v2_manifest_path'").fetchone()[0] == meta
    finally:
        ctx.close()


def test_changed_file_needs_exact_approval(old):
    src, db, dst = old
    md = src / "data/mineru/one.md"
    md.parent.mkdir(exist_ok=True)
    md.write_text("before", encoding="utf-8")
    from conftest import open_test_db
    writable = open_test_db(db)
    try:
        writable.upsert_file(4, "md", md, "one.md", hashlib.sha256(md.read_bytes()).hexdigest(),
                             md.stat().st_size, "2026-01-01")
    finally:
        writable.close()
    md.write_text("edited", encoding="utf-8")
    before = snapshot(src)
    plan = recovery.recover_copy(src, dst)
    assert plan["ok"] and len(plan["issues"]) == 1, plan
    issue = plan["issues"][0]
    def run(**kw):
        return recovery.recover_copy(src, dst, apply=True, plan_id=plan["plan_id"], **kw)
    assert run()["errors"][0]["code"] == "ACCEPT_REQUIRED"
    assert run(accept={issue["id"]: "0"*64})["errors"][0]["code"] == "ACCEPT_REQUIRED"
    assert not dst.exists() and before == snapshot(src)
    assert run(accept={issue["id"]: issue["sha256"]})["ok"]
    assert before == snapshot(src)
    assert (dst / "data/mineru/one.md").read_bytes() == md.read_bytes()
    ctx = bootstrap(dst)
    try:
        for table in ("papers_fts", "papers_fts3"):
            assert ctx.db._conn.execute(
                f"SELECT papers_id FROM {table} WHERE {table} MATCH 'edited' AND papers_id=4"
            ).fetchone()[0] == 4
    finally:
        ctx.close()


def test_stale_or_incomplete_source(old):
    src, db, dst = old
    plan = recovery.recover_copy(src, dst)
    with acquire_write_lease(src, db):
        assert recovery.recover_copy(src, dst)["errors"][0]["code"] == "SOURCE_BUSY"
    wal = Path(str(db) + "-wal")
    wal.write_bytes(b"not checkpointed")
    assert recovery.recover_copy(src, dst)["errors"][0]["code"] == "SOURCE_BUSY"
    wal.unlink()
    for f in (src / "data/library").glob("*.pdf"):
        f.write_bytes(b"%PDF-short")
    res = recovery.recover_copy(src, dst, apply=True, plan_id=plan["plan_id"])
    assert res["errors"][0]["code"] in ("INVALID_PDF", "STALE_PLAN"), res
    assert not dst.exists()


def test_cli_and_refusal(old, capsys):
    src, db, dst = old
    args = ["recover-copy", "--data-root", str(src), "--target", str(dst), "--json"]
    assert cli.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] and preview["plan_id"] and not dst.exists()
    assert cli.main(args + ["--apply", "--plan-id", "stale"]) != 0
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "STALE_PLAN"
    assert cli.main(args + ["--apply", "--dry-run"]) == 0 and not dst.exists()
    dst.mkdir()
    (dst / "keep").touch()
    assert not recovery.recover_copy(src, dst)["ok"]
    assert not recovery.recover_copy(src, src / "child")["ok"]
    assert not recovery.recover_copy(src, src)["ok"]
    assert (dst / "keep").exists()


def test_late_failure_does_not_leave_a_partial_copy(old, monkeypatch):
    src, db, dst = old
    dst.mkdir()
    original = snapshot(src)
    plan = recovery.recover_copy(src, dst)
    def fail(*args, **kwargs):
        raise OSError("injected failure")
    monkeypatch.setattr(recovery.libraries, "prepare", fail)
    out = recovery.recover_copy(src, dst, apply=True, plan_id=plan["plan_id"])
    assert not out["ok"] and "injected" in str(out["errors"]), out
    assert not list(dst.iterdir()) and not list(dst.parent.glob(".lh-copy-*"))
    assert snapshot(src) == original
