"""Task-recorded synchronous operations shared by API routes and AI tools.

Each operation creates a persistent task row, runs the domain service inside
that task's lifecycle, records per-item outcomes/events and writes a report
artifact under the task's own directory.  Failures are recorded honestly and
re-raised so HTTP routes keep their existing error mapping.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from . import importing as importing_service
from . import merge as merge_service
from . import tasks as tasks_service


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_report(db, task_id: int, root: Path | str, data: dict) -> dict:
    path = tasks_service.task_report_path(root, task_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2,
                          default=str)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        sha = _sha256_text(text)
        size = path.stat().st_size
        art = tasks_service.add_artifact(
            db, task_id, kind="report", scope="report", label="report.json",
            path=path, sha256=sha, size=size)
        return {"ok": True, "path": str(path), "sha256": sha, "size": size,
                "artifact_id": art["id"]}
    except OSError as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _load_report_from_task(db, root: Path | str, task: dict) -> dict:
    result = task.get("result") or {}
    path = result.get("report_path")
    if path:
        try:
            p = Path(path)
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"root": (task.get("params") or {}).get("root", ""),
            "papers": [], "errors": [], "duplicates": {},
            "scan_stats": {}, "reused": True}


def _finish_error(db, task_id: int, manager, message: str, code: str) -> None:
    try:
        tasks_service.finish_task(
            db, int(task_id), "failed", result={"error": message},
            worker_id=manager.boot_id, error_code=code,
            error_message=message, event_message=message, event_level="error")
    except Exception:
        pass


def run_import_folder(cfg, db, manager, root: str, enrich: bool, *,
                      idempotency_key: str | None = None,
                      created_by: str = "api") -> tuple[dict, dict]:
    """Run an import synchronously for CLI/API compatibility.

    New automation callers should use :func:`queue_import_folder`, which
    creates the durable task and returns immediately.
    """
    root_abs = Path(os.path.abspath(str(root)))
    if not root_abs.is_dir():
        raise ValueError(f"not a directory: {root}")
    task, reused = tasks_service.create_task(
        db, task_type="import_folder",
        params={"root": str(root_abs), "enrich": bool(enrich)},
        items=[], idempotency_key=idempotency_key, created_by=created_by,
        check_paper_conflict=False)
    if reused:
        return task, _load_report_from_task(db, cfg.root, task)
    tid = int(task["id"])
    try:
        return _execute_import_folder_task(cfg, db, manager, root_abs, bool(enrich), tid)
    except Exception as e:
        _finish_error(db, tid, manager, f"{type(e).__name__}: {e}", "IMPORT_FAILED")
        raise


def queue_import_folder(cfg, db, manager, root: str, enrich: bool, *,
                        idempotency_key: str | None = None,
                        created_by: str = "api") -> tuple[dict, dict]:
    """Create an import task and start it on the durable task manager.

    The function does no directory work on the caller thread. Repeating the
    same idempotency key returns the existing task and never starts a second
    writer.
    """
    root_abs = Path(os.path.abspath(str(root)))
    params = {"root": str(root_abs), "enrich": bool(enrich)}
    existing = tasks_service.lookup_idempotent(
        db, task_type="import_folder", idempotency_key=idempotency_key, params=params)
    if existing is not None:
        return existing, {"root": str(root_abs), "queued": True, "reused": True}
    if not root_abs.is_dir():
        raise ValueError(f"not a directory: {root}")
    task, reused = tasks_service.create_task(
        db, task_type="import_folder", params=params,
        items=[], idempotency_key=idempotency_key, created_by=created_by,
        check_paper_conflict=False)
    tid = int(task["id"])
    if not reused:
        try:
            manager.spawn(
                tid, _run_queued_import,
                args=(cfg, db, manager, root_abs, bool(enrich), tid),
                name=f"import-folder-{tid}")
        except Exception as e:
            tasks_service.finish_task(
                db, tid, "failed", error_code="IMPORT_FAILED",
                error_message=f"{type(e).__name__}: {e}")
            raise
    return task, {"root": str(root_abs), "queued": True, "reused": reused}


def _run_queued_import(cfg, db, manager, root_abs, enrich, task_id):
    try:
        _execute_import_folder_task(cfg, db, manager, root_abs, enrich, task_id)
    except Exception as e:
        _finish_error(db, task_id, manager, f"{type(e).__name__}: {e}",
                      "IMPORT_FAILED")


def _execute_import_folder_task(cfg, db, manager, root_abs: Path,
                                enrich: bool, task_id: int) -> tuple[dict, dict]:
    tid = int(task_id)
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        task = tasks_service.get_task(db, tid)
        return task, _load_report_from_task(db, cfg.root, task)
    report = importing_service.import_folder(
        cfg, db, str(root_abs), bool(enrich),
        should_cancel=lambda: manager.checkpoint(tid)["stop"])
    rdict = report.to_dict()
    items_ok = 0
    items_failed = 0
    for idx, p in enumerate(rdict.get("papers") or []):
        folder = p.get("folder") or ""
        prow = db._conn.execute(
            "SELECT id FROM papers WHERE import_root=? AND folder=?",
            (str(root_abs), folder)).fetchone()
        pid = int(prow["id"]) if prow else None
        outcome = "created" if p.get("created") else "updated"
        tasks_service.add_item(
            db, tid, item_key=f"paper:{idx}:{folder}", item_type="paper",
            paper_id=pid, status="succeeded", outcome=outcome,
            result={"folder": folder, "created": bool(p.get("created")),
                    "files_seen": p.get("files_seen", 0)})
        items_ok += 1
    for idx, err in enumerate(rdict.get("errors") or []):
        tasks_service.add_item(
            db, tid, item_key=f"error:{idx}", item_type="error",
            status="failed", outcome="error", reason=str(err)[:1000])
        items_failed += 1
    report_art = _write_report(db, tid, cfg.root, rdict)
    summary = {
        "root": str(root_abs), "enrich": bool(enrich),
        "papers_count": len(rdict.get("papers") or []),
        "errors_count": len(rdict.get("errors") or []),
        "items_ok": items_ok, "items_failed": items_failed,
        "report_path": report_art.get("path"),
        "report_sha256": report_art.get("sha256"),
    }
    summary["cancelled"] = bool(
        rdict.get("cancelled") or manager.checkpoint(tid).get("reason") == "cancel")
    final_status = ("cancelled" if summary["cancelled"] else
                    "succeeded" if items_failed == 0 else
                    "partial" if items_ok else "failed")
    tasks_service.finish_task(
        db, tid, final_status, result=summary, worker_id=manager.boot_id,
        event_message=(f"import finished: papers={summary['papers_count']} "
                       f"errors={summary['errors_count']}"),
        event_level="info" if final_status == "succeeded" else "warn")
    try:
        man = tasks_service.write_manifest(db, tid, cfg.root)
        if man.get("ok"):
            tasks_service.add_artifact(
                db, tid, kind="manifest", scope="manifest",
                label="manifest.json", path=man["path"],
                sha256=man["sha256"], size=man["size"])
    except Exception:
        pass
    return tasks_service.get_task(db, tid), rdict


def run_enrich_batch(cfg, db, manager, limit: int, *,
                     idempotency_key: str | None = None,
                     created_by: str = "api") -> tuple[dict, dict]:
    """Batch DOI completion (same behavior as POST /api/enrich/batch)."""
    import re as _re
    import time as _time
    from .. import importer as importer_mod
    cjk = _re.compile(r"[\u4e00-\u9fff]")
    limit = int(limit)
    todo = [r for r in db.list_papers(sort="year_desc")
            if not r["doi_normalized"]
            and (r["title"] or "")
            and not cjk.search(r["title"])]
    selected = todo[:limit]
    task, reused = tasks_service.create_task(
        db, task_type="enrich_batch", params={"limit": limit},
        items=[{"item_key": str(r["id"]), "paper_id": int(r["id"]),
                "item_type": "paper"} for r in selected],
        idempotency_key=idempotency_key, created_by=created_by)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES:
        return task, dict(task.get("result") or {})
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        return tasks_service.get_task(db, tid), dict(task.get("result") or {})
    attempted = new_dois = 0
    results: list[dict] = []
    try:
        for r in selected:
            if attempted and attempted % 10 == 0:
                _time.sleep(60)
            elif attempted:
                _time.sleep(6)
            attempted += 1
            try:
                out = importer_mod.enrich_from_remotes(
                    db, r["id"],
                    crossref_mailto=cfg.get("connectors.crossref.mailto"),
                    openalex_mailto=cfg.get("connectors.openalex.mailto"))
                got = db.paper_row(r["id"])["doi_normalized"]
                if got:
                    new_dois += 1
                entry = {"folder": r["folder"], "doi": got,
                         "crossref": out.get("crossref", {}).get("status"),
                         "openalex": out.get("openalex", {}).get("status")}
                results.append(entry)
                db.reindex_fts(r["id"])
                tasks_service.update_item(
                    db, tid, item_key=str(r["id"]), status="succeeded",
                    outcome="enriched", result=entry, finished=True)
            except Exception as e:
                entry = {"folder": r["folder"], "error": str(e)[:150]}
                results.append(entry)
                tasks_service.update_item(
                    db, tid, item_key=str(r["id"]), status="failed",
                    outcome="error", reason=str(e)[:200], result=entry,
                    finished=True)
    except Exception as e:
        _finish_error(db, tid, manager, f"{type(e).__name__}: {e}",
                      "ENRICH_FAILED")
        raise
    out = {"attempted": attempted, "new_dois": new_dois,
           "remaining_unprocessed": max(0, len(todo) - limit),
           "results": results}
    items = tasks_service.list_items(db, tid)
    final_status = tasks_service.derive_terminal_status(items)
    tasks_service.finish_task(
        db, tid, final_status, result=out, worker_id=manager.boot_id,
        event_message=f"enrich batch: attempted={attempted} new_dois={new_dois}",
        event_level="info" if final_status == "succeeded" else "warn")
    try:
        man = tasks_service.write_manifest(db, tid, cfg.root)
        if man.get("ok"):
            tasks_service.add_artifact(
                db, tid, kind="manifest", scope="manifest",
                label="manifest.json", path=man["path"],
                sha256=man["sha256"], size=man["size"])
    except Exception:
        pass
    return tasks_service.get_task(db, tid), out


def run_merge(cfg, db, manager, keep_id: int, drop_id: int, *,
              idempotency_key: str | None = None,
              created_by: str = "api") -> tuple[dict, dict]:
    keep_id, drop_id = int(keep_id), int(drop_id)
    if keep_id == drop_id:
        raise ValueError("cannot merge a paper into itself")
    if not db.paper_row(keep_id) or not db.paper_row(drop_id):
        raise KeyError("paper not found")
    task, reused = tasks_service.create_task(
        db, task_type="merge",
        params={"keep_id": keep_id, "drop_id": drop_id},
        items=[{"item_key": "keep", "paper_id": keep_id, "item_type": "paper"},
               {"item_key": "drop", "paper_id": drop_id, "item_type": "paper"}],
        idempotency_key=idempotency_key, created_by=created_by)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES:
        return task, dict(task.get("result") or {})
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        return tasks_service.get_task(db, tid), dict(task.get("result") or {})
    try:
        result = merge_service.merge_papers(db, keep_id, drop_id)
    except KeyError as e:
        _finish_error(db, tid, manager, str(e), "MERGE_NOT_FOUND")
        raise
    except ValueError as e:
        _finish_error(db, tid, manager, str(e), "MERGE_FAILED")
        raise
    except Exception as e:
        _finish_error(db, tid, manager, f"{type(e).__name__}: {e}",
                      "MERGE_FAILED")
        raise
    # drop paper is gone now: its item.paper_id was set NULL by ON DELETE SET NULL
    tasks_service.update_item(
        db, tid, item_key="keep", status="succeeded", outcome="kept",
        result={"merge_log_id": result.get("merge_log_id"),
                "kept": result.get("kept")}, finished=True,
        event_type="item_succeeded", event_message="merge kept paper")
    tasks_service.update_item(
        db, tid, item_key="drop", status="succeeded", outcome="dropped",
        result={"merge_log_id": result.get("merge_log_id"),
                "dropped": result.get("dropped")}, finished=True,
        event_type="item_succeeded",
        event_message="merge dropped paper (paper_id reference cleared by FK)")
    tasks_service.finish_task(
        db, tid, "succeeded", result=result, worker_id=manager.boot_id,
        event_message=f"merge finished: merge_log_id={result.get('merge_log_id')}")
    try:
        man = tasks_service.write_manifest(db, tid, cfg.root)
        if man.get("ok"):
            tasks_service.add_artifact(
                db, tid, kind="manifest", scope="manifest",
                label="manifest.json", path=man["path"],
                sha256=man["sha256"], size=man["size"])
    except Exception:
        pass
    return tasks_service.get_task(db, tid), result


def run_undo_merge(cfg, db, manager, merge_log_id: int, *,
                   idempotency_key: str | None = None,
                   created_by: str = "api") -> tuple[dict, dict]:
    merge_log_id = int(merge_log_id)
    task, reused = tasks_service.create_task(
        db, task_type="merge_undo", params={"merge_log_id": merge_log_id},
        items=[{"item_key": "undo", "item_type": "merge_log"}],
        idempotency_key=idempotency_key,
        created_by=created_by, check_paper_conflict=False)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES:
        return task, dict(task.get("result") or {})
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        return tasks_service.get_task(db, tid), dict(task.get("result") or {})
    try:
        result = merge_service.undo_merge(db, merge_log_id)
    except KeyError as e:
        _finish_error(db, tid, manager, str(e), "MERGE_NOT_FOUND")
        raise
    except ValueError as e:
        _finish_error(db, tid, manager, str(e), "MERGE_UNDO_CONFLICT")
        raise
    except Exception as e:
        _finish_error(db, tid, manager, f"{type(e).__name__}: {e}",
                      "MERGE_UNDO_FAILED")
        raise
    restored = result.get("restored_paper_id")
    tasks_service.update_item(
        db, tid, item_key="undo", status="succeeded", outcome="restored",
        paper_id=restored, result=result, finished=True,
        event_type="item_succeeded",
        event_message=f"undo merge_log {merge_log_id} restored paper {restored}")
    tasks_service.finish_task(
        db, tid, "succeeded", result=result, worker_id=manager.boot_id,
        event_message=f"merge undo finished: merge_log_id={merge_log_id}")
    try:
        man = tasks_service.write_manifest(db, tid, cfg.root)
        if man.get("ok"):
            tasks_service.add_artifact(
                db, tid, kind="manifest", scope="manifest",
                label="manifest.json", path=man["path"],
                sha256=man["sha256"], size=man["size"])
    except Exception:
        pass
    return tasks_service.get_task(db, tid), result
