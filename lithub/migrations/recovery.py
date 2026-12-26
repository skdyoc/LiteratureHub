"""Recover a closed v1 library into a separate, initially empty directory.

The source SQLite connection is immutable. VACUUM, metadata reconciliation,
schema migration and owner replacement happen only in a private staging tree.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .. import pathnorm, pdfcheck
from ..config import Config
from ..core import libraries
from ..core.lock import acquire_write_lease, probe_lock
from . import v1_to_v2 as mig


class Refused(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _closed(source, db):
    if probe_lock(source)["held"] is not False:
        raise Refused("SOURCE_BUSY", "源库仍在运行或无法确认锁状态，请关闭服务后重新检查。")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(db) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise Refused("SOURCE_BUSY", "源库存在未清空的事务日志，请正常退出旧版。不要删除日志。")


def _empty(path):
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise Refused("TARGET_NOT_EMPTY", "请选择一个空目录，不会覆盖已有文件。")


def _verify_source(source, db, expected):
    _closed(source, db)
    if mig._sha256_file(db) != expected:
        raise Refused("STALE_PLAN", "源数据库已变化，请重新检查。")


def _check_database(c):
    if mig._is_v2(c) or mig._v1_schema_errors(c):
        raise Refused("NOT_V1", "仅支持旧版 v1 文献库。新版库请使用备份与恢复。")
    if c.execute("PRAGMA foreign_key_check").fetchone():
        raise Refused("FOREIGN_KEYS", "发现外键错误，无法自动恢复。")
    problems = [x[0] for x in c.execute("PRAGMA integrity_check") if x[0] != "ok"]
    for problem in problems:
        for line in problem.splitlines():
            if line.strip() != "*** in database main ***" and not re.fullmatch(
                    r"Page \d+ is never used", line.strip()):
                raise Refused("INTEGRITY_FAILED", "发现未使用页以外的异常，已停止。\n" + problem)
    return problems


def _digests(c):
    """Compare unordered complete rows, including FTS rowids, after VACUUM."""
    tables = {}
    for name, in c.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
        cols = "rowid,*" if name in ("papers_fts", "papers_fts3") else "*"
        quoted = name.replace('"', '""')
        rows = sorted(hashlib.sha256(repr(tuple(row)).encode()).digest()
                      for row in c.execute(f'SELECT {cols} FROM "{quoted}"'))
        tables[name] = (len(rows), hashlib.sha256(b"".join(rows)).hexdigest())
    return tables


def _local_file(source, relative):
    if ".." in relative.parts or relative.is_absolute() or relative.drive or any(
            ":" in part for part in relative.parts):
        raise Refused("UNSAFE_PATH", "托管文件路径不安全，已停止。")
    p = source / relative
    disk = mig._io_path(p)
    if not disk.is_file():
        return None
    if Path(pathnorm.strip_long_prefix(str(disk.resolve()))) != p:
        raise Refused("UNSAFE_PATH", "托管目录内有链接或重定向，已停止。")
    return disk


def _inspect_files(c, source, original, target, result):
    inventory = {}
    updates = []
    for row in c.execute("SELECT * FROM files ORDER BY id"):
        raw = Path(pathnorm.strip_long_prefix(row["path"] or ""))
        rebased = None
        if not raw.is_absolute() and not raw.drive and not raw.anchor:
            raw = original / raw
        if any(raw.is_relative_to(original / "data" / folder)
               for folder in ("library", "mineru")):
            rel = raw.relative_to(original)
            if ".." in rel.parts:
                raise Refused("UNSAFE_PATH", "托管路径包含上级目录。")
            rebased = str(target / rel)
        local = None
        # Absolute and root-relative legacy references must resolve to the
        # same managed file, regardless of the process working directory.
        mapped = dict(row)
        if rebased:
            mapped["path"] = str(raw)
        for candidate in mig._managed_candidates(mapped, original):
            rel = Path(pathnorm.strip_long_prefix(str(candidate))).relative_to(original)
            local = _local_file(source, rel)
            if local:
                break
        if not local:
            if rebased or ("managed_name" in row.keys() and row["managed_name"]):
                result["missing_managed"] += 1
            else:
                result["external"] += 1
            if rebased:
                updates.append((row["id"], rebased, None))
            continue
        key = rel.as_posix()
        if key not in inventory:
            inventory[key] = (local.stat().st_size, mig._sha256_file(local))
        size, sha = inventory[key]
        issue = None
        if row["size"] != size or row["sha256"] != sha:
            if row["kind"] == "pdf" and not pdfcheck.is_complete(local):
                raise Refused("INVALID_PDF", f"文件 #{row['id']} 的 PDF 不完整，不能采用。")
            issue = dict(id=row["id"], paper_id=row["paper_id"], kind=row["kind"], name=key,
                         expected_size=row["size"], actual_size=size,
                         expected_sha256=row["sha256"], sha256=sha)
            result["issues"].append(issue)
        if issue or rebased:
            updates.append((row["id"], rebased, issue))
    result["managed_files"] = len(inventory)
    result["managed_bytes"] = sum(v[0] for v in inventory.values())
    return inventory, updates


def _update_fulltext(stage, db, issues):
    from .. import indexing
    from ..db import Database

    changed = sorted({it["paper_id"] for it in issues if it["kind"] == "md"})
    if not changed:
        return
    with acquire_write_lease(stage, db) as lease:
        with closing(Database.open_write(db, lease=lease, root=stage)) as library:
            store = library._asset_store_for(root=stage)
            with library.tx() as conn:
                for pid in changed:
                    state = indexing.rebuild_body_in_tx(store, conn, pid)
                    if state["status"] != "indexed":
                        raise Refused("INDEX_INCOMPLETE",
                                      f"第 {pid} 篇的正文无法完整重建，已停止以保留原有索引。")


def _build_copy(c, db, stage, target, updates, result):
    from ..maintenance import _new_restore_credentials

    c.execute("VACUUM INTO ?", (str(db),))
    with closing(sqlite3.connect(db)) as out:
        if _check_database(out) or _digests(c) != _digests(out):
            raise Refused("COPY_CHANGED", "重建后的库校验未通过，未交付副本。")
        with out:
            for fid, path, issue in updates:
                if path:
                    out.execute("UPDATE files SET path=? WHERE id=?", (path, fid))
                if issue:
                    out.execute("UPDATE files SET sha256=?,size=? WHERE id=?",
                                (issue["sha256"], issue["actual_size"], fid))
    with acquire_write_lease(stage, db):
        migrated = mig.migrate_database(db, root=stage, _copy_target=target)
        if not migrated["ok"]:
            raise Refused("MIGRATION_FAILED", str(migrated.get("errors", []))[:1500])
    _update_fulltext(stage, db, result["issues"])
    result["revoked_clients"] = _new_restore_credentials(stage, db, [])
    with closing(sqlite3.connect(db)) as out:
        audit_row = out.execute("SELECT report_json FROM schema_migrations "
                                "ORDER BY id DESC LIMIT 1").fetchone()
        if (not audit_row or json.loads(audit_row[0]).get("manifest_sha256") !=
                mig._sha256_file(stage / Path(migrated["manifest_path"]).relative_to(target))):
            raise Refused("AUDIT_FAILED", "升级备份的校验值不一致。")
        if (not mig._is_v2(out) or out.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or out.execute("PRAGMA foreign_key_check").fetchone()
                or out.execute("SELECT COUNT(*) FROM papers").fetchone()[0] != result["papers"]
                or out.execute("SELECT COUNT(DISTINCT legacy_file_id) FROM paper_assets"
                               ).fetchone()[0] != result["files"]):
            raise Refused("VERIFY_FAILED", "升级后完整性或附件关系校验失败。")


def _publish(stage, target):
    _empty(target)
    profiles = libraries.home() / "profiles"
    private = profiles / libraries.path_key(stage)
    final = profiles / libraries.path_key(target)
    if private.exists() or final.exists():
        raise Refused("PROFILE_EXISTS", "该位置已有本机配置，请选择未使用过的新目录。")
    existed = target.exists()
    removed = False
    try:
        libraries.prepare(stage, restored=True)
        marker = stage / "library.json"
        record = json.loads(marker.read_text(encoding="utf-8"))
        libraries._write(marker, dict(record, name=target.name))
        if existed:
            target.rmdir()
            removed = True
        private.rename(final)
        try:
            stage.rename(target)
        except Exception:
            final.rename(private)
            raise
    except Exception:
        if removed:
            target.mkdir(exist_ok=True)
        if private.exists():
            shutil.rmtree(private)
        raise


def recover_copy(source, target, *, apply=False, plan_id=None, accept=None,
                 original_root=None):
    """Preview by default. Apply needs the exact plan and per-file SHA approvals."""
    result = dict(ok=False, errors=[], issues=[], external=0, missing_managed=0,
                  status="failed", integrity=[], dry_run=not apply)
    stage = None
    try:
        source, target = Path(source).resolve(), Path(target).resolve()
        original = Path(original_root) if original_root else source
        if (not original.is_absolute() or ".." in original.parts
                or any(target.is_relative_to(base) or base.is_relative_to(target)
                       for base in (source, original, libraries.home() / "profiles"))):
            raise Refused("UNSAFE_TARGET", "源库、目标库和用户配置目录必须相互独立。")
        _empty(target)
        if (libraries.home() / "profiles" / libraries.path_key(target)).exists():
            raise Refused("PROFILE_EXISTS", "该位置已有本机配置，请选择未使用过的新目录。")
        db = Config.load(source, write_local=False).db_path().resolve()
        if not db.is_relative_to(source) or not db.is_file():
            raise Refused("SOURCE_NOT_FOUND", "未找到源目录内的旧版数据库，请核对配置及目录。")
        _closed(source, db)
        digest = mig._sha256_file(db)
        result.update(source=str(source), target=str(target), original_root=str(original),
                      source_sha256=digest)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
            c.row_factory = sqlite3.Row
            result["integrity"] = _check_database(c)
            result["papers"] = c.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
            result["files"] = c.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            inventory, updates = _inspect_files(c, source, original, target, result)
            result["plan_id"] = hashlib.sha256(json.dumps(
                [{k: v for k, v in result.items() if k != "dry_run"}, inventory], sort_keys=True).encode()).hexdigest()
            _verify_source(source, db, digest)
            if not apply:
                return dict(result, ok=True, status="preview")
            if not plan_id or plan_id != result["plan_id"]:
                raise Refused("STALE_PLAN", "没有匹配的预检结果，或库和附件已变化。请重新检查。")
            needed = {str(i["id"]): i["sha256"] for i in result["issues"]}
            if {str(k): v for k, v in (accept or {}).items()} != needed:
                raise Refused("ACCEPT_REQUIRED", "请逐项核实文件编号和磁盘 SHA-256，再创建副本。")
            target.parent.mkdir(exist_ok=True, parents=True)
            stage = Path(tempfile.mkdtemp(dir=target.parent, prefix=".lh-copy-"))
            (stage / "data").mkdir()
            for rel, (size, sha) in inventory.items():
                src = _local_file(source, Path(rel))
                dst = mig._io_path(stage / rel)
                dst.parent.mkdir(exist_ok=True, parents=True)
                if not src:
                    raise Refused("STALE_PLAN", f"源文件不可用，已停止。{rel}")
                shutil.copyfile(src, dst)
                if dst.stat().st_size != size or mig._sha256_file(dst) != sha:
                    raise Refused("STALE_PLAN", f"复制时文件发生变化。{rel}")
            _build_copy(c, stage / "data/library.db", stage, target, updates, result)
        _verify_source(source, db, digest)
        audit = dict(result, ok=True, status="created",
                     created_at=datetime.now(timezone.utc).isoformat())
        (stage / "recovery.json").write_text(json.dumps(
            audit, indent=2, ensure_ascii=False), encoding="utf-8")
        _publish(stage, target)
        stage = None
        return audit
    except Exception as exc:
        result["errors"].append(dict(code=getattr(exc, "code", "RECOVERY_FAILED"),
                                     message=str(exc)))
    finally:
        if stage and stage.exists():
            try:
                shutil.rmtree(mig._io_path(stage))
            except OSError as exc:
                result["errors"].append(dict(code="CLEANUP_FAILED", message=str(exc)))
    return result
