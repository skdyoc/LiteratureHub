"""External links. Enumeration never accesses an attachment or mounts a share."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import stat

from .. import indexing, pathnorm
from ..asset_store import AssetStore
from ..migrations import v1_to_v2 as mig


def _managed(asset):
    # Classify the declaration lexically. Resolving every path is slow and
    # can contact remote shares. Actual file access has its own containment check.
    storage = str(asset["storage_rel"] or "").replace("\\", "/")
    return storage.casefold().startswith(("data/library/", "data/mineru/"))


def _snapshot(db, asset_ids=None):
    if asset_ids is not None and (not isinstance(asset_ids, (list, tuple))
                                  or any(not isinstance(a, str) or not a for a in asset_ids)):
        raise ValueError("asset_ids 应为文件标识列表")
    selected = None if asset_ids is None else set(asset_ids)
    with db._lock:
        rows = db._conn.execute(
            "WITH RECURSIVE refs(asset_id,paper_id) AS ("
            "SELECT asset_id,paper_id FROM paper_assets WHERE status<>'superseded' UNION "
            "SELECT ac.child_asset_id,r.paper_id FROM asset_components ac "
            "JOIN refs r ON r.asset_id=ac.parent_asset_id) "
            "SELECT a.asset_id,a.kind,a.origin_path,a.storage_rel,a.sha256,a.size,"
            "r.paper_id FROM assets a JOIN refs r USING(asset_id) ORDER BY a.asset_id,r.paper_id"
        ).fetchall()
    result = {}
    for row in rows:
        aid = row["asset_id"]
        if (selected is not None and aid not in selected) or _managed(row):
            continue
        if aid not in result:
            result[aid] = dict(row)
            result[aid]["paper_ids"] = []
            del result[aid]["paper_id"]
        result[aid]["paper_ids"].append(int(row["paper_id"]))
    if selected is not None and selected != set(result):
        raise ValueError("所选外部引用已变化或不存在，请重新加载清单。")
    return result


def _candidates(asset, cfg):
    original = asset["origin_path"]
    options = [asset["storage_rel"], original]
    if cfg is not None and original:
        options.append(cfg.map_path(original))
    return list(dict.fromkeys(Path(p) for p in options if p and Path(p).is_absolute()))


def _signature(path):
    st = mig._io_path(path).stat()
    if not stat.S_ISREG(st.st_mode):
        raise OSError("目标不是普通文件")
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino


def _verify(path, asset):
    before = _signature(path)
    if before[0] != asset["size"] or mig._sha256_file(path) != asset["sha256"]:
        return "changed", before
    if _signature(path) != before:
        raise OSError("核验期间文件发生变化")
    return "available", before


def _describe(asset, cfg, probe):
    raw = str(asset["origin_path"] or asset["storage_rel"] or "")
    item = dict(asset_id=asset["asset_id"], path=raw, kind=asset["kind"],
                root=Path(pathnorm.strip_long_prefix(raw)).anchor or "未指定",
                paper_ids=asset["paper_ids"], exists=None, status="unchecked")
    if not probe:
        return item
    error = None
    for path in _candidates(asset, cfg):
        try:
            status, _ = _verify(path, asset)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            error = str(exc)
            continue
        item.update(path=str(path), exists=True, status=status)
        return item
    item.update(exists=False, status="unreadable" if error else "missing")
    if error:
        item["error"] = error
    return item


def external_assets(db, *, cfg=None, root=None, probe=True, asset_ids=None):
    """List active external references, optionally verify size and SHA-256."""
    assets = _snapshot(db, asset_ids) if db.is_v2 else {}
    items = [_describe(a, cfg, probe) for a in assets.values()]
    counts = Counter(i["status"] for i in items)
    return dict(ok=True, total=len(items), items=items,
                missing_paths=[i["path"] for i in items if i["status"] == "missing"],
                **{s: counts[s] for s in ("missing", "changed", "available", "unreadable", "unchecked")})


def _identity(root, old, new, snapshot, scope, items, partial):
    data = [str(root), str(old), str(new), snapshot, scope, items, partial]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _problem(result, code, message):
    result.update(ok=False, code=code, message=message)
    result["errors"].insert(0, {"code": code, "error": message, "message": message})
    return result


def relocate_external_assets(db, old_root, new_root, *, cfg=None, root=None,
                             dry_run=True, asset_ids=None, verified_only=False, plan_id=None):
    """Preview and apply a scoped re-link. New files are never moved or modified."""
    report = dict(ok=True, dry_run=bool(dry_run), planned=0, relocated=0, skipped=0,
                  verified_only=bool(verified_only), errors=[], items=[])
    if not db.is_v2:
        return _problem(report, "NOT_V2", "请先升级文献库。")
    try:
        old = Path(pathnorm.strip_long_prefix(str(old_root)))
        new = Path(pathnorm.strip_long_prefix(str(new_root)))
        if not old.is_absolute() or not new.is_absolute() or ".." in old.parts or ".." in new.parts:
            raise ValueError("原目录和新目录必须是绝对路径。")
        if not new.is_dir():
            raise ValueError("找不到新目录。")
        new = new.resolve()
        store = AssetStore(cfg, db, root=root or getattr(cfg, "root", mig._infer_root(db.path)))
        snapshot = _snapshot(db, asset_ids)
        scope = None if asset_ids is None else sorted(set(asset_ids))
        plans = []
        for aid, asset in snapshot.items():
            candidate = next((Path(pathnorm.strip_long_prefix(str(p))) for p in _candidates(asset, cfg)
                              if Path(pathnorm.strip_long_prefix(str(p))).is_relative_to(old)), None)
            if candidate is None:
                continue
            rel = candidate.relative_to(old)
            item = dict(asset_id=aid, old_path=asset["origin_path"], new_path=str(new / rel),
                        exists=False, paper_ids=asset["paper_ids"])
            report["items"].append(item)
            try:
                dest = pathnorm.safe_join(new, rel.as_posix())
                status, stamp = _verify(dest, asset)
                item.update(exists=True, status=status)
                if status != "available":
                    raise ValueError("目标文件的大小或 SHA-256 与库中记录不同")
                plans.append((asset, dest, stamp, rel))
            except (OSError, ValueError) as exc:
                item["error"] = item["message"] = str(exc)
                item.setdefault("status", "missing" if isinstance(exc, FileNotFoundError) else "unreadable")
                report["errors"].append(item)
        report.update(planned=len(plans), skipped=len(report["errors"]))
        report["plan_id"] = _identity(store.root, old, new, snapshot, scope,
                                      report["items"], bool(verified_only))
        if not dry_run and plan_id is not None and plan_id != report["plan_id"]:
            return _problem(report, "STALE_PLAN", "预览已过期，文件或引用已变化，请重新检查。")
        if report["errors"] and (not verified_only or not plans):
            report.update(ok=False, code="RELOCATION_CONFLICT",
                          message="存在无法核实的文件，未修改任何引用。")
            return report
        if not plans or dry_run:
            return report
        # Snapshot again under an immediate transaction. This catches changed
        # paper links, adoption and edits made while the disk checks ran.
        with db._immediate_tx() as c:
            if snapshot != _snapshot(db, asset_ids):
                raise ValueError("核验期间引用已变化，请重新预览。")
            affected = set()
            for asset, dest, stamp, rel in plans:
                if pathnorm.safe_join(new, rel.as_posix()) != dest or _signature(dest) != stamp:
                    raise ValueError(f"核验期间文件已变化，未写入。{dest}")
                aid = asset["asset_id"]
                c.execute("UPDATE assets SET storage_rel=NULL, origin_path=?, status='available',"
                          " updated_at=? WHERE asset_id=?", (str(dest), mig._now(), aid))
                c.execute("UPDATE files_legacy SET path=? WHERE id IN "
                          "(SELECT legacy_file_id FROM paper_assets WHERE asset_id=? "
                          "AND legacy_file_id IS NOT NULL AND status<>'superseded')", (str(dest), aid))
                c.execute("UPDATE asset_origins SET is_primary=0 WHERE asset_id=?", (aid,))
                store._add_origin(c, aid, "relocated", str(dest), primary=True)
                c.execute("UPDATE asset_origins SET is_primary=1, active=1 WHERE asset_id=? "
                          "AND origin_kind='relocated' AND path_norm=?",
                          (aid, pathnorm.normalize_abs_path(dest)))
                if asset["kind"] in ("pdf", "md"):
                    for pid in asset["paper_ids"]:
                        store._refresh_statuses(c, pid, (asset["kind"],))
                if asset["kind"] == "md":
                    checked = indexing.validate_asset_in_tx(db, c, aid, cfg=cfg, root=store.root)
                    if not checked["ok"]:
                        raise ValueError(checked.get("error") or f"Markdown 校验失败 {aid}")
                    affected.update(asset["paper_ids"])
                else:
                    indexing.set_asset_index_state_in_tx(c, aid, state="indexed",
                                                         indexed_sha256=asset["sha256"])
            for pid in sorted(affected):
                rebuilt = indexing.rebuild_body_in_tx(store, c, pid)
                if rebuilt["status"] != "indexed":
                    raise ValueError(f"第 {pid} 篇正文无法完整重建，已撤销本次修改。")
        report["relocated"] = len(plans)
    except Exception as exc:
        return _problem(report, "RELOCATION_FAILED", str(exc))
    return report
