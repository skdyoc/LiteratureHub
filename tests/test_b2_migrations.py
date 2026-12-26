"""2.0-b2 schema additions stay on schema_version=2 and are applied to an
existing v2 database only by the explicit, backup-first migration patch
(tasks + AI tool confirmation tables).  Temp DBs only.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from lithub.migrations import check_migration, create_v1_database, migrate_database

TASK_TABLES = ("tasks", "task_items", "task_events", "task_artifacts")
TOOL_TABLES = ("tool_requests", "tool_invocations")


def _fresh_v2(root: Path) -> Path:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"}}), encoding="utf-8")
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    res = migrate_database(db, root=root)
    assert res["ok"] and res["status"] == "migrated", res
    return db


def _tables(db: Path) -> dict[str, str]:
    with sqlite3.connect(str(db)) as c:
        return {r[0]: r[1] for r in c.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table','view')")}


def _triggers(db: Path) -> set[str]:
    with sqlite3.connect(str(db)) as c:
        return {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}


def _backups(root: Path) -> list:
    p = root / "data" / "backups"
    return sorted(p.iterdir()) if p.is_dir() else []


def test_new_v1_to_v2_database_includes_task_and_tool_tables(tmp_path):
    root = tmp_path / "fresh"
    db = _fresh_v2(root)
    tables = _tables(db)
    for name in TASK_TABLES + TOOL_TABLES:
        assert tables.get(name) == "table", name
    trig = _triggers(db)
    assert {"tool_invocations_no_update", "tool_invocations_no_delete"} <= trig
    with sqlite3.connect(str(db)) as c:
        assert c.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
    chk = check_migration(db, root=root)
    assert chk["status"] == "already_migrated" and chk["needs_migration"] is False


def test_v2_missing_task_tables_reports_and_patches_with_backup_first(tmp_path):
    root = tmp_path / "patch-tasks"
    db = _fresh_v2(root)
    with sqlite3.connect(str(db)) as c:
        for t in ("task_artifacts", "task_events", "task_items", "tasks"):
            c.execute(f"DROP TABLE {t}")
        c.commit()
    n_backups = len(_backups(root))
    chk = check_migration(db, root=root)
    assert chk["status"] == "needs_migration" and chk["needs_migration"] is True
    assert chk["needs_v2_tasks_patch"] is True
    assert "needs_v2_ai_tools_patch" not in chk
    assert len(_backups(root)) == n_backups        # check is read-only
    res = migrate_database(db, root=root)
    assert res["ok"] is True and res["status"] == "migrated", res
    assert res["task_tables"] == "created"
    assert Path(res["backup_path"]).is_file()
    assert Path(res["manifest_path"]).is_file()
    assert len(_backups(root)) == n_backups + 1
    tables = _tables(db)
    for name in TASK_TABLES:
        assert tables.get(name) == "table"
    with sqlite3.connect(str(db)) as c:
        mid = c.execute(
            "SELECT migration_id FROM schema_migrations "
            "WHERE migration_id LIKE 'v2-tasks-%'").fetchone()
        assert mid
        assert c.execute(
            "SELECT COUNT(*) FROM task_events").fetchone()[0] == 0
    again = migrate_database(db, root=root)
    assert again["ok"] and again["status"] == "already_migrated"
    assert check_migration(db, root=root)["status"] == "already_migrated"
    assert len(_backups(root)) == n_backups + 1    # idempotent: no extra backup


def test_v2_missing_tool_tables_reports_and_patches_with_backup(tmp_path):
    root = tmp_path / "patch-tools"
    db = _fresh_v2(root)
    with sqlite3.connect(str(db)) as c:
        c.execute("DROP TABLE tool_invocations")
        c.execute("DROP TABLE tool_requests")
        c.commit()
    n_backups = len(_backups(root))
    chk = check_migration(db, root=root)
    assert chk["status"] == "needs_migration"
    assert chk["needs_v2_ai_tools_patch"] is True
    assert "needs_v2_tasks_patch" not in chk
    res = migrate_database(db, root=root)
    assert res["ok"] is True and res["status"] == "migrated", res
    assert res["tool_tables"] == "created"
    assert len(_backups(root)) == n_backups + 1
    assert Path(res["manifest_path"]).is_file()
    tables = _tables(db)
    for name in TOOL_TABLES:
        assert tables.get(name) == "table"
    trig = _triggers(db)
    assert {"tool_invocations_no_update", "tool_invocations_no_delete"} <= trig
    with sqlite3.connect(str(db)) as c:
        assert c.execute(
            "SELECT migration_id FROM schema_migrations "
            "WHERE migration_id LIKE 'v2-ai-tools-%'").fetchone()
    assert migrate_database(db, root=root)["status"] == "already_migrated"


def test_v2_missing_both_task_and_tool_tables_patch_both_and_keep_data(tmp_path):
    root = tmp_path / "patch-both"
    db = _fresh_v2(root)
    with sqlite3.connect(str(db)) as c:
        c.execute("INSERT INTO papers(import_root, folder, title, created_at, "
                  "updated_at) VALUES('test','p1','Kept paper','now','now')")
        c.commit()
        for t in ("task_artifacts", "task_events", "task_items", "tasks",
                  "tool_invocations", "tool_requests"):
            c.execute(f"DROP TABLE {t}")
        c.commit()
    chk = check_migration(db, root=root)
    assert chk["needs_v2_tasks_patch"] is True
    assert chk["needs_v2_ai_tools_patch"] is True
    n_backups = len(_backups(root))
    res = migrate_database(db, root=root)
    assert res["ok"] and res["status"] == "migrated", res
    assert res["task_tables"] == "created" and res["tool_tables"] == "created"
    assert len(res.get("patch_ids") or res.get("migration_ids") or []) == 2
    assert len(_backups(root)) == n_backups + 2
    with sqlite3.connect(str(db)) as c:
        assert c.execute("SELECT title FROM papers WHERE folder='p1'").fetchone()[0] == "Kept paper"
        ids = [r[0] for r in c.execute(
            "SELECT migration_id FROM schema_migrations ORDER BY id")]
    assert any(i.startswith("v2-tasks-") for i in ids)
    assert any(i.startswith("v2-ai-tools-") for i in ids)
    assert migrate_database(db, root=root)["status"] == "already_migrated"


def test_task_service_on_unpatched_v2_db_returns_schema_migration_required(tmp_path):
    root = tmp_path / "api-missing"
    db = _fresh_v2(root)
    with sqlite3.connect(str(db)) as c:
        for t in ("tool_invocations", "tool_requests",
                  "task_artifacts", "task_events", "task_items", "tasks"):
            c.execute(f"DROP TABLE {t}")
        c.commit()
    from lithub.core import bootstrap as cb
    from lithub.services import tasks as ts
    from lithub.services import tooling
    from lithub.ai_tools.errors import ToolError
    ctx = cb.bootstrap(root, mode="write", command="probe-missing-tasks")
    try:
        import pytest
        with pytest.raises(ts.TaskError) as ei:
            ts.list_tasks(ctx.db)
        assert ei.value.code == "TASK_SCHEMA_MIGRATION_REQUIRED"
        assert ei.value.status_code == 409
        with pytest.raises(ToolError) as ei2:
            tooling.ensure_schema(ctx.db)
        assert ei2.value.code == "TOOL_SCHEMA_MIGRATION_REQUIRED"
        with pytest.raises(ts.TaskError) as ei3:
            ts.update_state(ctx.db, 1, {"x": 1})
        assert ei3.value.code == "TASK_SCHEMA_MIGRATION_REQUIRED"
        with pytest.raises(ts.TaskError) as ei4:
            ts.add_item(ctx.db, 1, item_key="x")
        assert ei4.value.code == "TASK_SCHEMA_MIGRATION_REQUIRED"
    finally:
        ctx.close()

def test_brand_new_database_is_current_v2(tmp_path):
    from lithub.core.bootstrap import bootstrap

    root = tmp_path / "new"
    ctx = bootstrap(root, mode="write", ensure_owner=False)
    try:
        assert ctx.db.is_v2
        assert ctx.db._conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
        for name in ("assets", "files_legacy", "tasks", "task_items",
                     "task_events", "task_artifacts", "tool_requests",
                     "tool_invocations", "api_clients"):
            assert ctx.db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone()
        assert ctx.db._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        ctx.close()
