"""Create a movable v2 library from a consistent, read-only source snapshot."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .. import indexing, maintenance, pathnorm
from ..asset_store import AssetStore, _file_meta
from ..core import libraries
from ..core.lock import acquire_write_lease
from ..db import Database
from ..migrations.v1_to_v2 import _sqlite_backup_to
from ..migrations.schema import TASK_TABLES, TOOL_TABLES


@contextmanager
def _snapshot(db):
    with tempfile.TemporaryDirectory(prefix="lithub-portable-") as tmp:
        path = Path(tmp) / "library.db"
        with acquire_write_lease(Path(tmp), path) as lease:
            with db._lock:
                if not db.is_v2 or db._conn.in_transaction:
                    raise ValueError("请先完成文献库升级或当前事务。")
                _sqlite_backup_to(db._conn, path)
            with closing(Database.open_write(path, root=tmp, lease=lease)) as copy:
                yield copy._conn


def _check_target(root, target):
    if (maintenance._path_within(target, root) or maintenance._path_within(root, target)
            or maintenance._protected_real(target / "data/library.db")):
        raise ValueError("目标目录不得与源库重叠或指向受保护的库。")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("目标必须是空目录或尚不存在的新目录。")
    profile = libraries.home() / "profiles" / libraries.path_key(target)
    if profile.exists() and any(profile.iterdir()):
        raise ValueError("此位置已关联旧机器配置，请另选新目录。")


def _destination(asset, source):
    # Never use a database identifier or imported filename as a path component.
    key = hashlib.sha256(asset["asset_id"].encode()).hexdigest()
    kind = asset["kind"]
    if kind == "pdf":
        return f"data/library/{key}.pdf"
    if kind == "md":
        return f"data/mineru/{key}.md"
    suffix = source.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
        suffix = ".bin"
    return f"data/mineru/.components/{key}{suffix}"


def _source_path(asset, root, cfg):
    # Legacy origin_path may be relative. Never resolve it against the process
    # working directory, and add the Windows long prefix before the first probe.
    for candidate in maintenance._asset_candidates(asset, root, cfg):
        if not candidate.is_absolute():
            candidate = root / candidate
        if not candidate.is_absolute():
            continue
        candidate = pathnorm.maybe_long_path(candidate)
        if candidate.is_file():
            return candidate.resolve(strict=True)
    raise ValueError("文件缺失或无法读取")


def _inventory(snapshot, store, report):
    root = store.root
    protected = [base / sub for base in (root, libraries.profile(root))
                 for sub in ("config", "secrets", "data/chrome-profile")]
    if store.cfg:
        for key in ("cdp.user_data_dir", "ai.api_key_file", "mineru.token_file",
                    "elsevier.api_key_file", "unpaywall.email_file"):
            value = store.cfg.get("connectors." + key)
            if value:
                protected.append(store.cfg.resolve_data_path(value))
    protected = {pathnorm.normalize_abs_path(pathnorm.maybe_long_path(p).resolve())
                 for p in protected}
    prefixes = tuple(p + "/" for p in protected)
    managed = tuple(pathnorm.normalize_abs_path(root / sub) + "/"
                    for sub in ("data/library", "data/mineru"))
    items = []
    for row in snapshot.execute("SELECT * FROM assets ORDER BY asset_id"):
        asset = dict(row)
        aid = asset["asset_id"]
        try:
            path = _source_path(asset, root, store.cfg)
            key = pathnorm.normalize_abs_path(path)
            if key in protected or key.startswith(prefixes):
                raise ValueError("附件位于机器配置、凭据或浏览器目录")
            if _file_meta(path) != (asset["sha256"], asset["size"]):
                raise ValueError("大小或 SHA-256 与登记信息不一致")
            rel = _destination(asset, path)
            external = not (maintenance._is_managed_rel(asset["storage_rel"] or "")
                            and key.startswith(managed))
            items.append(dict(asset_id=aid, source=str(path), storage_rel=rel,
                              sha256=asset["sha256"], size=asset["size"], external=external))
            report["external"] += int(external)
            report["bytes"] += asset["size"]
        except (OSError, ValueError) as exc:
            name = asset["storage_rel"] or asset["origin_path"]
            report["errors"].append(dict(asset_id=aid, message=f"{name}（{aid}）  {exc}"))
    report["planned"] = len(items)
    return items


def _prepare_snapshot(snapshot, store, items):
    # Machine-specific queues, authorization, and retry receipts cannot follow
    # the library. VACUUM INTO keeps deleted rows and free pages off the target.
    tables = {r[0] for r in snapshot.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    with snapshot:
        for table in (*reversed(TASK_TABLES), *TOOL_TABLES, "jobs", "api_clients",
                      "asset_operations", "asset_origins"):
            if table in tables:
                snapshot.execute(f"DELETE FROM {table}")
        for item in items:
            rel, aid = item["storage_rel"], item["asset_id"]
            snapshot.execute("UPDATE assets SET storage_rel=?,origin_path=? WHERE asset_id=?",
                             (rel, rel, aid))
            store._add_origin(snapshot, aid, "managed", rel, primary=True)
        snapshot.execute(
            "UPDATE files_legacy SET path=(SELECT a.storage_rel FROM paper_assets p "
            "JOIN assets a USING(asset_id) WHERE p.legacy_file_id=files_legacy.id), "
            "managed=0, managed_name=NULL WHERE id IN "
            "(SELECT legacy_file_id FROM paper_assets WHERE legacy_file_id IS NOT NULL)")


def _publish(snapshot, target, root, items, report):
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".lithub-export-", dir=target.parent))
    removed = False
    try:
        database = stage / "data/library.db"
        database.parent.mkdir()
        snapshot.execute("VACUUM INTO ?", (str(database),))
        for item in items:
            maintenance._copy_file(item["source"], pathnorm.safe_join(stage, item["storage_rel"]))
        libraries.prepare(stage, restored=True)
        marker = stage / "library.json"
        metadata = json.loads(marker.read_text(encoding="utf-8"))
        libraries._write(marker, dict(metadata, name=target.name))
        # No mappings and no fallback to the old machine, including for history
        # and Markdown components. Reopen the actual on-disk database.
        checked = maintenance.verify_library(
            database, root=stage, mode="full",
            managed_asset_paths={i["asset_id"]: i["storage_rel"] for i in items})
        if not checked["ok"]:
            report["errors"].extend(checked["errors"])
            raise ValueError("副本完整性校验失败。")
        _check_target(root, target)
        if target.exists():
            target.rmdir()
            removed = True
        stage.rename(target)
        stage = None
    finally:
        if stage is not None:
            if removed:
                target.mkdir(exist_ok=True)
            shutil.rmtree(stage)


def export_portable(db, target, *, cfg=None, root=None, dry_run=True, plan_id=""):
    """Preview or confirm a self-contained copy. Only the private snapshot is edited."""
    report = dict(ok=False, dry_run=dry_run, target=str(target), plan_id="", planned=0,
                  external=0, bytes=0, errors=[], items=[], verified=False)
    try:
        if not isinstance(dry_run, bool) or not target or not Path(target).is_absolute():
            raise ValueError("请选择换机副本目录的绝对路径。")
        root = Path(root or getattr(cfg, "root", None) or indexing.infer_db_root(db.path)).resolve()
        target = Path(target).resolve()
        report["target"] = str(target)
        _check_target(root, target)
        store = AssetStore(cfg, db, root=root)
        with _snapshot(db) as snapshot:
            items = _inventory(snapshot, store, report)
            report["items"] = items
            if report["errors"]:
                return dict(report, code="ASSET_CONFLICT", message="附件校验失败，请检查冲突项后重试。")
            identity = [str(db.path.resolve()), str(root), str(target), maintenance._digests(snapshot), items]
            token = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            report["plan_id"] = token
            if dry_run:
                return dict(report, ok=True, message="预检通过，尚未创建副本。")
            if not plan_id or plan_id != token:
                return dict(report, code="STALE_PLAN", message="预检已失效，请重新预检并确认。")
            _prepare_snapshot(snapshot, store, items)
            _publish(snapshot, target, root, items, report)
            return dict(report, ok=True, verified=True, message="换机副本已生成并通过独立校验。")
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        report["errors"].append({"message": str(exc)})
        return dict(report, code="PORTABLE_FAILED", message=str(exc))
