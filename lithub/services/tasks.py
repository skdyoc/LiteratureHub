"""Persistent task center service (2.0-b2).

Pure database/domain operations on ``tasks`` / ``task_items`` /
``task_events`` / ``task_artifacts``.  All writes go through the active
``Database`` transaction helpers (never a raw sqlite3 connection), so the
vocabulary, lease/heartbeat rules and single-writer lease are enforced the
same way everywhere.

Design rules (see the approved 2.0 plan):

* statuses: queued / running / awaiting_user / succeeded / partial / failed /
  cancelled / interrupted / expired;
* ``worker_id`` is the owning process boot id; the worker renews
  ``lease_until`` (60s) from a 15s heartbeat;
* only a task whose lease has expired AND whose worker is confirmed dead is
  recovered, with a conditional UPDATE that can succeed at most once;
* interrupted CDP/browser tasks keep ``inspection_required=1`` and are never
  re-run automatically;
* failure cleanup may only delete ``scope='task_temp'`` artifacts strictly
  inside the task's own temporary directory - manifests, final assets,
  original files and other tasks are never touched;
* events are bounded per task (compaction keeps the head/tail and adds a
  summary event); messages/data are redacted and truncated.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .. import pathnorm
from ..logging_utils import redact

TASK_STATUSES = (
    "queued", "running", "awaiting_user", "succeeded", "partial", "failed",
    "cancelled", "interrupted", "expired",
)
ACTIVE_STATUSES = ("queued", "running", "awaiting_user")
TERMINAL_STATUSES = ("succeeded", "partial", "failed", "cancelled",
                     "interrupted", "expired")
ITEM_STATUSES = (
    "queued", "running", "awaiting_user", "succeeded", "failed",
    "cancelled", "interrupted", "expired",
)
ITEM_ACTIVE_STATUSES = ("queued", "running", "awaiting_user")
INSPECTION_TASK_TYPES = ("cdp_batch",)

LEASE_S = 60.0
HEARTBEAT_S = 15.0
CANCEL_GRACE_S = 30.0
EVENT_LIMIT = 500
EVENT_HEAD = 20
EVENT_MESSAGE_MAX = 1000
EVENT_DATA_MAX = 2000

_REQUIRED_TABLES = ("tasks", "task_items", "task_events", "task_artifacts")


class TaskError(Exception):
    """Structured task error mapped to the API error envelope."""

    def __init__(self, message: str, *, code: str = "task_error",
                 status_code: int = 400, details: Any = None):
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code)
        self.details = details


class TaskNotFound(TaskError):
    def __init__(self, task_id: Any):
        super().__init__(f"task {task_id} not found", code="TASK_NOT_FOUND",
                         status_code=404, details={"task_id": task_id})


class TaskConflict(TaskError):
    def __init__(self, message: str, *, code: str = "TASK_CONFLICT",
                 details: Any = None):
        super().__init__(message, code=code, status_code=409, details=details)


class TaskIdempotencyConflict(TaskConflict):
    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message, code="TASK_IDEMPOTENCY_CONFLICT",
                         details=details)


class TaskInspectionRequired(TaskConflict):
    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message, code="TASK_INSPECTION_REQUIRED",
                         details=details)


class TaskInvalid(TaskError):
    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message, code="TASK_INVALID", status_code=422,
                         details=details)


# ------------------------------------------------------------------ helpers

def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return _fmt(datetime.now(timezone.utc))


def _plus(seconds: float, base: datetime | None = None) -> str:
    return _fmt((base or datetime.now(timezone.utc))
                + timedelta(seconds=float(seconds)))


def _minus(seconds: float, base: datetime | None = None) -> str:
    return _fmt((base or datetime.now(timezone.utc))
                - timedelta(seconds=float(seconds)))


def future_iso(seconds: float) -> str:
    return _plus(seconds)


def canonical_json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False,
                          default=str)
    except (TypeError, ValueError) as e:
        raise TaskInvalid(f"parameters are not JSON serializable: {e}") from e


def hash_params(params: Any) -> tuple[str, str]:
    raw = canonical_json(params if params is not None else {})
    return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _jload(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _ensure_schema(db) -> None:
    try:
        rows = db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('tasks','task_items','task_events','task_artifacts')").fetchall()
        names = {str(r[0]) for r in rows}
    except Exception as e:
        raise TaskError(
            f"task tables are unavailable: {type(e).__name__}: {e}",
            code="TASK_SCHEMA_MIGRATION_REQUIRED", status_code=409) from e
    if not set(_REQUIRED_TABLES) <= names:
        raise TaskError(
            "task center tables are missing in this database; run "
            "`lithub migrate --check` then `lithub migrate --apply` (a backup "
            "is taken first)", code="TASK_SCHEMA_MIGRATION_REQUIRED",
            status_code=409,
            details={"missing": sorted(set(_REQUIRED_TABLES) - names)})


def task_temp_root(root: Path | str, task_id: int) -> Path:
    return Path(root) / "data" / "tasks" / f"t{int(task_id)}"


def task_manifest_path(root: Path | str, task_id: int) -> Path:
    return Path(root) / "data" / "task_manifests" / f"t{int(task_id)}.json"


def task_report_path(root: Path | str, task_id: int) -> Path:
    return task_temp_root(root, task_id) / "report.json"


def _serialize_flag(val: Any) -> bool:
    return bool(int(val)) if val is not None else False


def serialize_task(row: Any) -> dict:
    d = dict(row)
    for key in ("params_json", "state_json", "result_json"):
        raw_key = key[:-5]
        d[raw_key] = _jload(d.get(key), {})
    for key in ("cancel_requested", "inspection_required",
                "requires_inspection"):
        d[key] = _serialize_flag(d.get(key))
    return d


def serialize_item(row: Any) -> dict:
    d = dict(row)
    d["result"] = _jload(d.pop("result_json", "{}"), {})
    for key in ("inspection_required", "active"):
        if key in d:
            d[key] = _serialize_flag(d.get(key))
    return d


def serialize_artifact(row: Any) -> dict:
    return dict(row)


def serialize_event(row: Any) -> dict:
    d = dict(row)
    d["data"] = _jload(d.pop("data_json", "{}"), {})
    return d


def _row_task(db, task_id: int):
    return db._conn.execute("SELECT * FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone()


def _sanitized_text(text: Any, limit: int = EVENT_MESSAGE_MAX) -> str:
    s = redact("" if text is None else str(text))
    return s[:limit]


def _sanitized_data(data: Any) -> dict:
    def clean(v: Any, depth: int = 0) -> Any:
        if depth > 6:
            return "..."
        if isinstance(v, str):
            return redact(v)[:500]
        if isinstance(v, (int, float, bool)) or v is None:
            return v
        if isinstance(v, dict):
            out = {}
            for i, (k, val) in enumerate(v.items()):
                if i >= 50:
                    out["..."] = "truncated"
                    break
                ks = redact(str(k))[:100]
                if any(t in ks.lower() for t in
                       ("token", "secret", "password", "authorization", "api_key")):
                    out[ks] = "***"
                else:
                    out[ks] = clean(val, depth + 1)
            return out
        if isinstance(v, (list, tuple, set)):
            out = [clean(x, depth + 1) for x in list(v)[:50]]
            if len(v) > 50:
                out.append("...")
            return out
        return redact(str(v))[:500]

    try:
        raw = json.dumps(clean(data if data is not None else {}),
                         ensure_ascii=False, default=str)
    except Exception:
        raw = "{}"
    if len(raw) > EVENT_DATA_MAX:
        return {"truncated": True, "preview": raw[:EVENT_DATA_MAX - 64]}
    return _jload(raw, {})


def _insert_event_in_tx(c, task_id: int, event_type: str, message: str = "",
                        *, item_id: int | None = None, level: str = "info",
                        data: Any = None, ts: str | None = None) -> int:
    if level not in ("info", "warn", "error"):
        level = "info"
    clean_data = _sanitized_data(data)
    cur = c.execute(
        "INSERT INTO task_events(task_id, item_id, ts, level, event_type, "
        "message, data_json) VALUES(?,?,?,?,?,?,?)",
        (int(task_id), item_id, ts or now_iso(), level,
         str(event_type or "event")[:80], _sanitized_text(message),
         json.dumps(clean_data, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), default=str)))
    event_id = int(cur.lastrowid)
    _enforce_event_limit(c, int(task_id))
    return event_id


def _enforce_event_limit(c, task_id: int, limit: int = EVENT_LIMIT) -> None:
    try:
        cnt = int(c.execute("SELECT COUNT(*) FROM task_events WHERE task_id=?",
                            (task_id,)).fetchone()[0])
        if cnt <= limit:
            return
        ids = [int(r[0]) for r in c.execute(
            "SELECT id FROM task_events WHERE task_id=? ORDER BY id", (task_id,))]
        head_n = min(EVENT_HEAD, max(0, limit // 4))
        tail_n = max(0, limit - head_n - 1)
        head = ids[:head_n]
        tail = ids[-tail_n:] if tail_n else []
        keep = set(head) | set(tail)
        remove = [i for i in ids if i not in keep]
        # keep the table bounded even when a single statement inserted many
        for i in range(0, len(remove), 400):
            batch = remove[i:i + 400]
            c.execute("DELETE FROM task_events WHERE id IN (%s)"
                      % ",".join("?" for _ in batch), batch)
        c.execute(
            "INSERT INTO task_events(task_id, item_id, ts, level, event_type, "
            "message, data_json) VALUES(?,?,?,?,?,?,?)",
            (task_id, None, now_iso(), "info", "events_compacted",
             f"compacted {len(remove)} older events (kept head/tail)",
             json.dumps({"compacted": len(remove), "kept": len(keep),
                         "limit": limit}, ensure_ascii=False,
                        sort_keys=True, separators=(",", ":"))))
    except Exception:
        return


def append_event(db, task_id: int, event_type: str, message: str = "", *,
                 item_id: int | None = None, level: str = "info",
                 data: Any = None) -> dict:
    _ensure_schema(db)
    with db.tx() as c:
        if not c.execute("SELECT 1 FROM tasks WHERE id=?",
                         (int(task_id),)).fetchone():
            raise TaskNotFound(task_id)
        eid = _insert_event_in_tx(c, int(task_id), event_type, message,
                                  item_id=item_id, level=level, data=data)
        row = c.execute("SELECT * FROM task_events WHERE id=?",
                        (eid,)).fetchone()
        return serialize_event(row)


def _sync_legacy_job(c, task_id: int, status: str | None = None,
                     detail: str | None = None) -> None:
    row = c.execute("SELECT legacy_job_id FROM tasks WHERE id=?",
                    (task_id,)).fetchone()
    if not row or row["legacy_job_id"] is None:
        return
    sets, args = [], []
    if status is not None:
        sets.append("status=?")
        args.append(status)
    if detail is not None:
        sets.append("detail=?")
        args.append(str(detail)[:500])
    if not sets:
        return
    sets.append("updated_at=?")
    args.append(now_iso())
    args.append(int(row["legacy_job_id"]))
    c.execute("UPDATE jobs SET %s WHERE id=?" % ", ".join(sets), args)


# --------------------------------------------------------------- task CRUD

def create_task(db, *, task_type: str, params: dict | None = None,
                items: Iterable[dict] | None = None,
                idempotency_key: str | None = None,
                created_by: str = "", requires_inspection: bool = False,
                legacy_job: dict | None = None,
                retry_of_task_id: int | None = None,
                check_paper_conflict: bool = True,
                item_max_attempts: int = 3,
                max_attempts: int | None = None,
                created_at: str | None = None) -> tuple[dict, bool]:
    """Create a queued task with items inside one immediate transaction.

    Returns ``(task_dict, reused)``.  Repeating the same
    ``(task_type, idempotency_key)`` with identical canonical params returns
    the existing task (reused=True); different params raise
    :class:`TaskIdempotencyConflict`.  An active task of the same type
    holding the same paper raises :class:`TaskConflict`.
    """
    _ensure_schema(db)
    task_type = str(task_type or "").strip()
    if not task_type:
        raise TaskInvalid("task_type is required")
    params = params if isinstance(params, dict) else (params or {})
    params_json, params_hash = hash_params(params)
    raw_key = idempotency_key
    ikey = str(raw_key).strip() if raw_key is not None else ""
    ikey = ikey or None
    norm_items: list[dict] = []
    seen_keys: set[str] = set()
    seen_papers: set[int] = set()
    for idx, raw in enumerate(items or ()):
        if not isinstance(raw, dict):
            raise TaskInvalid("task items must be objects")
        pid = raw.get("paper_id")
        if pid is not None:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                raise TaskInvalid(f"item paper_id must be an integer: {pid!r}")
        key = raw.get("item_key")
        if key is None or str(key).strip() == "":
            key = str(pid if pid is not None else idx)
        key = str(key)
        if key in seen_keys:
            raise TaskInvalid(f"duplicate item_key {key!r}")
        if pid is not None:
            if pid in seen_papers:
                # duplicate papers in one request are rejected explicitly
                raise TaskInvalid(f"duplicate paper_id {pid} in one task")
            seen_papers.add(pid)
        seen_keys.add(key)
        max_a = raw.get("max_attempts")
        if max_a is None:
            max_a = max_attempts if max_attempts is not None else item_max_attempts
        norm_items.append({
            "item_key": key,
            "ordinal": int(raw.get("ordinal", idx)),
            "item_type": str(raw.get("item_type") or
                             ("paper" if pid is not None else "item")),
            "paper_id": pid,
            "status": str(raw.get("status") or "queued"),
            "outcome": str(raw.get("outcome") or ""),
            "reason": str(raw.get("reason") or ""),
            "source": str(raw.get("source") or ""),
            "via": str(raw.get("via") or ""),
            "attempts": int(raw.get("attempts") or 0),
            "retry_count": int(raw.get("retry_count") or 0),
            "max_attempts": int(max_a),
            "idempotency_key": str(raw.get("idempotency_key") or ""),
            "inspection_required": 1 if raw.get("inspection_required") else 0,
            "result_json": raw.get("result_json") if isinstance(
                raw.get("result_json"), str) else canonical_json(
                    raw.get("result") or {}),
        })

    def _existing_by_idem(c):
        return c.execute(
            "SELECT * FROM tasks WHERE task_type=? AND idempotency_key=?",
            (task_type, ikey)).fetchone()

    try:
        with db._immediate_tx() as c:
            if ikey:
                ex = _existing_by_idem(c)
                if ex is not None:
                    if str(ex["params_hash"]) == params_hash:
                        return serialize_task(ex), True
                    raise TaskIdempotencyConflict(
                        f"task type {task_type!r} already has idempotency key "
                        f"{ikey!r} with different parameters",
                        details={"existing_task_id": int(ex["id"]),
                                 "task_type": task_type})
            if check_paper_conflict and seen_papers:
                placeholders = ",".join("?" for _ in seen_papers)
                rows = c.execute(
                    "SELECT ti.paper_id, t.id AS task_id, t.status "
                    "FROM task_items ti JOIN tasks t ON t.id=ti.task_id "
                    "WHERE ti.task_type=? AND ti.active=1 AND "
                    f"ti.paper_id IN ({placeholders}) AND t.status IN "
                    "('queued','running','awaiting_user')",
                    [task_type, *sorted(seen_papers)]).fetchall()
                if rows:
                    conflicts = [{"paper_id": int(r["paper_id"]),
                                  "task_id": int(r["task_id"]),
                                  "status": r["status"]} for r in rows]
                    raise TaskConflict(
                        "an active task of the same type already handles "
                        "these papers", code="TASK_CONFLICT",
                        details={"task_type": task_type,
                                 "conflicts": conflicts})
            ts = created_at or now_iso()
            legacy_job_id = None
            if legacy_job is not None:
                detail = str(legacy_job.get("detail") or "")
                cur = c.execute(
                    "INSERT INTO jobs(kind, paper_id, status, detail, "
                    "created_at, updated_at) VALUES(?,?,?,?,?,?)",
                    (str(legacy_job.get("kind") or task_type),
                     legacy_job.get("paper_id"), str(legacy_job.get("status") or "running"),
                     detail[:500], ts, ts))
                legacy_job_id = int(cur.lastrowid)
            state_json = canonical_json(
                legacy_job.get("state") if isinstance(legacy_job, dict)
                and isinstance(legacy_job.get("state"), dict) else {})
            cur = c.execute(
                "INSERT INTO tasks(task_type, status, requires_inspection, "
                "idempotency_key, params_json, params_hash, state_json, "
                "result_json, created_by, retry_of_task_id, legacy_job_id, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_type, "queued", 1 if requires_inspection else 0, ikey,
                 params_json, params_hash, state_json, "{}", str(created_by or ""),
                 int(retry_of_task_id) if retry_of_task_id is not None else None,
                 legacy_job_id, ts, ts))
            task_id = int(cur.lastrowid)
            for it in norm_items:
                c.execute(
                    "INSERT INTO task_items(task_id, task_type, item_key, "
                    "ordinal, item_type, paper_id, status, outcome, reason, "
                    "source, via, attempts, retry_count, max_attempts, "
                    "idempotency_key, inspection_required, active, result_json, "
                    "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, task_type, it["item_key"], it["ordinal"],
                     it["item_type"], it["paper_id"], it["status"],
                     it["outcome"], it["reason"], it["source"], it["via"],
                     it["attempts"], it["retry_count"], it["max_attempts"],
                     it["idempotency_key"] or
                     f"{task_type}:{task_id}:{it['item_key']}",
                     it["inspection_required"], 1, it["result_json"], ts))
            _insert_event_in_tx(
                c, task_id, "task_created",
                f"task created ({task_type}, items={len(norm_items)})",
                data={"task_type": task_type, "item_count": len(norm_items),
                      "retry_of_task_id": retry_of_task_id})
            row = c.execute("SELECT * FROM tasks WHERE id=?",
                            (task_id,)).fetchone()
            return serialize_task(row), False
    except sqlite3.IntegrityError as e:
        # Concurrent same-key/idempotency or active-paper race: re-read and
        # answer honestly.
        try:
            if ikey:
                ex = db._conn.execute(
                    "SELECT * FROM tasks WHERE task_type=? AND idempotency_key=?",
                    (task_type, ikey)).fetchone()
                if ex is not None:
                    if str(ex["params_hash"]) == params_hash:
                        return serialize_task(ex), True
                    raise TaskIdempotencyConflict(
                        "idempotency conflict", details={
                            "existing_task_id": int(ex["id"])})
            if seen_papers and check_paper_conflict:
                placeholders = ",".join("?" for _ in seen_papers)
                rows = db._conn.execute(
                    "SELECT ti.paper_id, t.id AS task_id, t.status "
                    "FROM task_items ti JOIN tasks t ON t.id=ti.task_id "
                    "WHERE ti.task_type=? AND ti.active=1 AND "
                    f"ti.paper_id IN ({placeholders}) AND t.status IN "
                    "('queued','running','awaiting_user')",
                    [task_type, *sorted(seen_papers)]).fetchall()
                if rows:
                    raise TaskConflict(
                        "an active task of the same type already handles "
                        "these papers", code="TASK_CONFLICT",
                        details={"task_type": task_type,
                                 "conflicts": [
                                     {"paper_id": int(r["paper_id"]),
                                      "task_id": int(r["task_id"]),
                                      "status": r["status"]} for r in rows]})
        except TaskError:
            raise
        except Exception:
            pass
        raise TaskConflict(f"task integrity conflict: {e}") from e


def lookup_idempotent(db, *, task_type: str, idempotency_key: str | None,
                      params: dict | None = None) -> dict | None:
    """Return the task already created for (task_type, key) with same params.

    Raises TaskIdempotencyConflict when the key exists with different params.
    Reads only; returns None when the key was never used.
    """
    _ensure_schema(db)
    ikey = str(idempotency_key).strip() if idempotency_key is not None else ""
    if not ikey:
        return None
    _, phash = hash_params(params or {})
    row = db._conn.execute(
        "SELECT * FROM tasks WHERE task_type=? AND idempotency_key=?",
        (str(task_type), ikey)).fetchone()
    if row is None:
        return None
    if str(row["params_hash"]) != phash:
        raise TaskIdempotencyConflict(
            f"task type {task_type!r} already has idempotency key {ikey!r} "
            "with different parameters",
            details={"existing_task_id": int(row["id"]),
                     "task_type": task_type})
    return serialize_task(row)


def get_task(db, task_id: int, *, include_items: bool = False) -> dict:
    _ensure_schema(db)
    row = _row_task(db, task_id)
    if not row:
        raise TaskNotFound(task_id)
    task = serialize_task(row)
    if include_items:
        task["items"] = list_items(db, int(task_id))
    return task


def resolve_task(db, ident: int, *, task_type: str | None = None,
                 prefer_legacy: bool = True) -> dict | None:
    """Resolve a legacy batch id or task id without namespace collisions.

    ``legacy_job_id`` (the historical ``batch_id``) and ``tasks.id`` are
    separate namespaces that can numerically collide.  Batch endpoints pass a
    batch id, so by default a matching ``legacy_job_id`` wins; the task API
    uses :func:`get_task` for a pure ``tasks.id`` lookup.  If the matched row
    has a different ``task_type`` we return ``None`` rather than falling
    through to the other namespace.
    """
    _ensure_schema(db)
    ident = int(ident)
    if prefer_legacy:
        row = db._conn.execute(
            "SELECT * FROM tasks WHERE legacy_job_id=? ORDER BY id DESC LIMIT 1",
            (ident,)).fetchone()
        if row is None:
            row = db._conn.execute("SELECT * FROM tasks WHERE id=?",
                                   (ident,)).fetchone()
    else:
        row = db._conn.execute("SELECT * FROM tasks WHERE id=?",
                               (ident,)).fetchone()
        if row is None:
            row = db._conn.execute(
                "SELECT * FROM tasks WHERE legacy_job_id=? ORDER BY id DESC LIMIT 1",
                (ident,)).fetchone()
    if row is None:
        return None
    if task_type and row["task_type"] != task_type:
        return None
    return serialize_task(row)


def list_tasks(db, *, status: Any = None, task_type: str | None = None,
               paper_id: int | None = None,
               legacy_job_id: int | None = None,
               limit: int = 50, offset: int = 0) -> list[dict]:
    _ensure_schema(db)
    sql = "SELECT DISTINCT t.* FROM tasks t"
    args: list[Any] = []
    if paper_id is not None:
        sql += " JOIN task_items ti ON ti.task_id=t.id"
    where: list[str] = []
    if status:
        vals = [status] if isinstance(status, str) else list(status)
        vals = [str(v) for v in vals if str(v) in TASK_STATUSES]
        if not vals:
            return []
        where.append("t.status IN (%s)" % ",".join("?" for _ in vals))
        args.extend(vals)
    if task_type:
        where.append("t.task_type=?")
        args.append(str(task_type))
    if paper_id is not None:
        where.append("ti.paper_id=?")
        args.append(int(paper_id))
    if legacy_job_id is not None:
        where.append("t.legacy_job_id=?")
        args.append(int(legacy_job_id))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.id DESC LIMIT ? OFFSET ?"
    args.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
    return [serialize_task(r) for r in db._conn.execute(sql, args).fetchall()]


def add_item(db, task_id: int, *, item_key: str,
             item_type: str = "", paper_id: int | None = None,
             status: str = "queued", outcome: str = "", reason: str = "",
             source: str = "", via: str = "", result: Any = None,
             idempotency_key: str = "", max_attempts: int = 3,
             attempts: int = 0, retry_count: int = 0,
             inspection_required: bool = False,
             active: bool | None = None) -> dict:
    """Add one item to a task (mostly for sync operations that discover
    their per-paper items while running). Idempotent on ``item_key``."""
    _ensure_schema(db)
    if status not in ITEM_STATUSES:
        raise TaskInvalid(f"invalid task item status {status!r}")
    if active is None:
        active = 1 if status in ITEM_ACTIVE_STATUSES else 0
    ts = now_iso()
    with db._immediate_tx() as c:
        task = c.execute("SELECT * FROM tasks WHERE id=?",
                         (int(task_id),)).fetchone()
        if not task:
            raise TaskNotFound(task_id)
        if task["status"] in TERMINAL_STATUSES:
            raise TaskConflict(
                f"task {task_id} is already {task['status']}; terminal tasks "
                "cannot accept new items", code="TASK_TERMINAL",
                details={"task_id": int(task_id), "status": task["status"]})
        ex = c.execute("SELECT * FROM task_items WHERE task_id=? AND item_key=?",
                       (int(task_id), str(item_key))).fetchone()
        if ex is not None:
            return serialize_item(ex)
        ordinal = int(c.execute(
            "SELECT COALESCE(MAX(ordinal), -1) + 1 FROM task_items WHERE task_id=?",
            (int(task_id),)).fetchone()[0])
        ikey = (str(idempotency_key).strip() if idempotency_key else "") or (
            f"{task['task_type']}:{int(task_id)}:{item_key}")
        res_json = canonical_json(result if result is not None else {})
        cur = c.execute(
            "INSERT INTO task_items(task_id, task_type, item_key, ordinal, "
            "item_type, paper_id, status, outcome, reason, source, via, attempts, "
            "retry_count, max_attempts, idempotency_key, inspection_required, "
            "active, result_json, started_at, finished_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(task_id), task["task_type"], str(item_key), ordinal,
             str(item_type or ""), int(paper_id) if paper_id is not None else None,
             status, str(outcome or "")[:500], redact(str(reason or ""))[:1000],
             str(source or "")[:120], str(via or "")[:120], int(attempts),
             int(retry_count), int(max_attempts), ikey,
             1 if inspection_required else 0, 1 if active else 0, res_json,
             ts if status != "queued" else None,
             ts if status not in ITEM_ACTIVE_STATUSES else None, ts))
        row = c.execute("SELECT * FROM task_items WHERE id=?",
                        (int(cur.lastrowid),)).fetchone()
        return serialize_item(row)


def list_items(db, task_id: int) -> list[dict]:
    _ensure_schema(db)
    if not db._conn.execute("SELECT 1 FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone():
        raise TaskNotFound(task_id)
    return [serialize_item(r) for r in db._conn.execute(
        "SELECT * FROM task_items WHERE task_id=? ORDER BY ordinal, id",
        (int(task_id),)).fetchall()]


def _item_by_ref(c, task_id: int, item_id: int | None = None,
                 item_key: str | None = None):
    if item_id is not None:
        return c.execute("SELECT * FROM task_items WHERE task_id=? AND id=?",
                         (int(task_id), int(item_id))).fetchone()
    if item_key is not None:
        return c.execute("SELECT * FROM task_items WHERE task_id=? AND item_key=?",
                         (int(task_id), str(item_key))).fetchone()
    return None


def update_item(db, task_id: int, *, item_id: int | None = None,
                item_key: str | None = None, status: str | None = None,
                outcome: str | None = None, reason: str | None = None,
                source: str | None = None, via: str | None = None,
                attempts: int | None = None, increment_attempts: bool = False,
                result: Any = None, started: bool = False, finished: bool = False,
                inspection_required: bool | None = None, active: bool | None = None,
                idempotency_key: str | None = None,
                paper_id: int | None = None,
                event_type: str | None = None, event_message: str = "",
                event_data: Any = None, event_level: str = "info",
                allow_terminal: bool = False) -> dict:
    _ensure_schema(db)
    if status is not None and status not in ITEM_STATUSES:
        raise TaskInvalid(f"invalid task item status {status!r}")
    ts = now_iso()
    with db._immediate_tx() as c:
        trow = c.execute("SELECT status FROM tasks WHERE id=?",
                         (int(task_id),)).fetchone()
        if not trow:
            raise TaskNotFound(task_id)
        if trow["status"] in TERMINAL_STATUSES and not allow_terminal:
            raise TaskConflict(
                f"task {task_id} is already {trow['status']}; terminal tasks "
                "cannot be modified by workers", code="TASK_TERMINAL",
                details={"task_id": int(task_id), "status": trow["status"]})
        row = _item_by_ref(c, int(task_id), item_id=item_id, item_key=item_key)
        if row is None:
            raise TaskNotFound(f"item {item_id if item_id is not None else item_key}")
        sets: list[str] = []
        args: list[Any] = []
        if status is not None:
            sets.append("status=?"); args.append(status)
        if outcome is not None:
            sets.append("outcome=?"); args.append(str(outcome)[:500])
        if reason is not None:
            sets.append("reason=?"); args.append(redact(str(reason))[:1000])
        if source is not None:
            sets.append("source=?"); args.append(str(source)[:120])
        if via is not None:
            sets.append("via=?"); args.append(str(via)[:120])
        if increment_attempts:
            sets.append("attempts=attempts+1")
        elif attempts is not None:
            sets.append("attempts=?"); args.append(int(attempts))
        if result is not None:
            sets.append("result_json=?")
            args.append(result if isinstance(result, str)
                        else canonical_json(result))
        if started:
            sets.append("started_at=COALESCE(started_at, ?)"); args.append(ts)
        if finished:
            sets.append("finished_at=COALESCE(finished_at, ?)"); args.append(ts)
        if inspection_required is not None:
            sets.append("inspection_required=?")
            args.append(1 if inspection_required else 0)
        if active is not None:
            sets.append("active=?")
            args.append(1 if active else 0)
        if idempotency_key is not None:
            sets.append("idempotency_key=?")
            args.append(str(idempotency_key))
        if paper_id is not None:
            sets.append("paper_id=?")
            args.append(int(paper_id))
        sets.append("updated_at=?")
        args.append(ts)
        args.append(int(row["id"]))
        try:
            c.execute("UPDATE task_items SET %s WHERE id=?" % ", ".join(sets), args)
        except sqlite3.IntegrityError as e:
            raise TaskConflict(f"task item conflict: {e}") from e
        if event_type:
            _insert_event_in_tx(c, int(task_id), event_type, event_message,
                                item_id=int(row["id"]), level=event_level,
                                data=event_data, ts=ts)
        out = c.execute("SELECT * FROM task_items WHERE id=?",
                        (int(row["id"]),)).fetchone()
        return serialize_item(out)


def start_task(db, task_id: int, worker_id: str, *,
               lease_s: float | None = None) -> dict:
    _ensure_schema(db)
    if lease_s is None:
        lease_s = LEASE_S
    ts = now_iso()
    until = _plus(lease_s)
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        if row["status"] != "queued" or int(row["cancel_requested"] or 0):
            return {"started": False, "status": row["status"],
                    "task": serialize_task(row)}
        cur = c.execute(
            "UPDATE tasks SET status='running', worker_id=?, lease_until=?, "
            "heartbeat_at=?, started_at=COALESCE(started_at, ?), updated_at=? "
            "WHERE id=? AND status='queued' AND cancel_requested=0",
            (str(worker_id), until, ts, ts, ts, int(task_id)))
        if cur.rowcount != 1:
            row = c.execute("SELECT * FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone()
            return {"started": False,
                    "status": row["status"] if row else "missing",
                    "task": serialize_task(row) if row else None}
        _insert_event_in_tx(c, int(task_id), "task_started",
                            f"worker {worker_id[:12]} started the task",
                            data={"worker_id": worker_id, "lease_until": until})
        out = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        return {"started": True, "status": out["status"],
                "task": serialize_task(out)}


def checkpoint_status(db, task_id: int, *, worker_id: str | None = None) -> dict:
    _ensure_schema(db)
    row = db._conn.execute("SELECT * FROM tasks WHERE id=?",
                           (int(task_id),)).fetchone()
    if not row:
        return {"stop": True, "reason": "missing", "task": None}
    task = serialize_task(row)
    if task["status"] not in ACTIVE_STATUSES:
        return {"stop": True, "reason": "terminal", "task": task}
    if int(row["cancel_requested"] or 0):
        return {"stop": True, "reason": "cancel", "task": task}
    if (task["status"] == "queued"
            and not str(row["worker_id"] or "")):
        # Spawned but not started yet: no worker owns a lease, so a worker id
        # mismatch here is not a lost lease.  start_task claims ownership.
        return {"stop": False, "reason": "", "task": task}
    if worker_id is not None and str(row["worker_id"] or "") != str(worker_id):
        return {"stop": True, "reason": "lost", "task": task}
    return {"stop": False, "reason": "", "task": task}


def set_task_awaiting(db, task_id: int, *, waiting: bool,
                      awaiting_until: str | None = None,
                      worker_id: str | None = None,
                      event_message: str = "") -> dict:
    _ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        if waiting:
            if row["status"] not in ACTIVE_STATUSES:
                return serialize_task(row)
            c.execute(
                "UPDATE tasks SET status='awaiting_user', "
                "awaiting_since=COALESCE(awaiting_since, ?), awaiting_until=?, "
                "updated_at=? WHERE id=? AND status IN ('queued','running','awaiting_user')",
                (ts, awaiting_until, ts, int(task_id)))
            _insert_event_in_tx(c, int(task_id), "awaiting_user",
                                event_message or "waiting for a human decision",
                                data={"awaiting_until": awaiting_until})
        else:
            c.execute(
                "UPDATE tasks SET status='running', awaiting_since=NULL, "
                "awaiting_until=NULL, updated_at=? WHERE id=? AND status='awaiting_user'",
                (ts, int(task_id)))
            _insert_event_in_tx(c, int(task_id), "awaiting_user_resolved",
                                event_message or "human decision resolved")
        out = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        return serialize_task(out)


def heartbeat_worker(db, worker_id: str, *,
                     lease_s: float | None = None) -> list[int]:
    """Renew leases for this worker's active tasks; returns renewed task ids."""
    _ensure_schema(db)
    if db.read_only:
        return []
    if lease_s is None:
        lease_s = LEASE_S
    ts = now_iso()
    until = _plus(lease_s)
    with db._immediate_tx() as c:
        rows = c.execute(
            "SELECT id FROM tasks WHERE worker_id=? AND status IN "
            "('running','awaiting_user')", (str(worker_id),)).fetchall()
        ids = [int(r["id"]) for r in rows]
        if not ids:
            return []
        c.execute(
            "UPDATE tasks SET heartbeat_at=?, lease_until=?, updated_at=? "
            "WHERE worker_id=? AND status IN ('running','awaiting_user')",
            (ts, until, ts, str(worker_id)))
        return ids


def derive_terminal_status(items_or_statuses: Iterable[Any], *,
                           cancelled: bool = False) -> str:
    if cancelled:
        return "cancelled"
    statuses: list[str] = []
    for it in items_or_statuses:
        statuses.append(it if isinstance(it, str) else str(it.get("status") or "queued"))
    if not statuses:
        return "succeeded"
    total = len(statuses)
    succ = statuses.count("succeeded")
    if succ == total:
        return "succeeded"
    if succ > 0:
        return "partial"
    if statuses.count("interrupted") > 0:
        return "interrupted"
    if statuses.count("failed") > 0:
        return "failed"
    if statuses.count("cancelled") == total:
        return "cancelled"
    if statuses.count("cancelled") > 0:
        return "cancelled"
    if statuses.count("expired") > 0:
        return "expired"
    return "failed"


def finish_task(db, task_id: int, status: str | None = None, *,
                result: dict | None = None, worker_id: str | None = None,
                error_code: str = "", error_message: str = "",
                inspection_required: bool | None = None,
                cancelled: bool = False,
                event_message: str = "", event_level: str = "info",
                sync_job_status: str | None = None,
                sync_job_detail: str | None = None,
                allow_from_any: bool = False) -> dict:
    """Finish a task with conditional guards; never overwrites a terminal row."""
    _ensure_schema(db)
    if status is None:
        items = list_items(db, task_id)
        status = derive_terminal_status(items, cancelled=cancelled)
    if status not in TERMINAL_STATUSES:
        raise TaskInvalid(f"invalid terminal status {status!r}")
    ts = now_iso()
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        checks = ["id=?"]
        args: list[Any] = [int(task_id)]
        if not allow_from_any:
            checks.append("status IN ('queued','running','awaiting_user')")
        if worker_id is not None:
            checks.append("worker_id=?")
            args.append(str(worker_id))
        new_result = result
        if new_result is None:
            try:
                new_result = _jload(row["result_json"], {})
            except Exception:
                new_result = {}
        result_json = canonical_json(new_result)
        insp = int(row["inspection_required"] or 0)
        if inspection_required is not None:
            insp = 1 if inspection_required else 0
        cur = c.execute(
            "UPDATE tasks SET status=?, result_json=?, error_code=?, "
            "error_message=?, inspection_required=?, finished_at=?, "
            "updated_at=?, awaiting_since=NULL, awaiting_until=NULL, "
            "lease_until=NULL WHERE " + " AND ".join(checks),
            [status, result_json, str(error_code or "")[:120],
             _sanitized_text(error_message or "", 2000), insp, ts, ts, *args])
        if cur.rowcount != 1:
            fresh = c.execute("SELECT * FROM tasks WHERE id=?",
                              (int(task_id),)).fetchone()
            return {"ok": False, "already_terminal": bool(
                fresh and fresh["status"] in TERMINAL_STATUSES),
                "reason": "guard_rejected",
                "task": serialize_task(fresh) if fresh else None}
        c.execute("UPDATE task_items SET active=0, updated_at=? "
                  "WHERE task_id=? AND active=1", (ts, int(task_id)))
        _insert_event_in_tx(
            c, int(task_id), "task_finished",
            event_message or f"task finished: {status}",
            level=event_level,
            data={"status": status, "error_code": error_code,
                  "inspection_required": bool(insp)})
        if sync_job_status is not None or sync_job_detail is not None:
            _sync_legacy_job(c, int(task_id), sync_job_status, sync_job_detail)
        out = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        return {"ok": True, "task": serialize_task(out)}


def request_cancel(db, task_id: int) -> dict:
    _ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        if row["status"] in TERMINAL_STATUSES:
            return {"ok": False, "already_terminal": True,
                    "status": row["status"], "state": row["status"],
                    "immediate": False, "task": serialize_task(row)}
        if row["status"] == "queued":
            result = {"cancelled": True, "reason": "cancelled_before_start"}
            c.execute(
                "UPDATE tasks SET status='cancelled', cancel_requested=1, "
                "cancel_requested_at=COALESCE(cancel_requested_at, ?), "
                "finished_at=?, updated_at=?, awaiting_since=NULL, "
                "awaiting_until=NULL, lease_until=NULL, result_json=? "
                "WHERE id=? AND status='queued'",
                (ts, ts, ts, canonical_json(result), int(task_id)))
            c.execute(
                "UPDATE task_items SET status='cancelled', outcome='cancelled', "
                "reason=COALESCE(NULLIF(reason,''), 'cancelled before start'), "
                "active=0, finished_at=COALESCE(finished_at, ?), updated_at=? "
                "WHERE task_id=? AND status IN ('queued','running','awaiting_user')",
                (ts, ts, int(task_id)))
            _insert_event_in_tx(c, int(task_id), "task_cancelled",
                                "queued task cancelled immediately")
            _sync_legacy_job(c, int(task_id), "done", "cancelled")
            out = c.execute("SELECT * FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone()
            return {"ok": True, "immediate": True, "state": "cancelled",
                    "status": "cancelled", "task": serialize_task(out)}
        # running / awaiting_user
        c.execute(
            "UPDATE tasks SET cancel_requested=1, "
            "cancel_requested_at=COALESCE(cancel_requested_at, ?), updated_at=? "
            "WHERE id=? AND status IN ('running','awaiting_user')",
            (ts, ts, int(task_id)))
        if row["status"] == "awaiting_user":
            # mark the currently waiting items cancelled and release the wait
            c.execute(
                "UPDATE task_items SET status='cancelled', "
                "outcome='cancelled_by_user', reason='用户取消', "
                "finished_at=COALESCE(finished_at, ?), updated_at=? "
                "WHERE task_id=? AND status='awaiting_user'",
                (ts, ts, int(task_id)))
            # clear any pending panel decision state (the worker wakes and exits)
            state = _jload(row["state_json"], {})
            cdp = state.get("cdp") if isinstance(state.get("cdp"), dict) else None
            if cdp is not None:
                cdp["cancelled"] = True
                if isinstance(cdp.get("pending"), dict):
                    cdp["pending"]["decision"] = "cancel"
                    cdp["pending"]["request"] = "cancel"
                c.execute("UPDATE tasks SET state_json=?, awaiting_since=NULL, "
                          "awaiting_until=NULL, updated_at=? WHERE id=?",
                          (canonical_json(state), ts, int(task_id)))
        _insert_event_in_tx(c, int(task_id), "cancel_requested",
                            "cancellation requested; worker stops at the next checkpoint",
                            data={"previous_status": row["status"]})
        out = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        return {"ok": True, "immediate": False, "state": "cancelling",
                "status": out["status"], "task": serialize_task(out)}


# ------------------------------------------------------------- state helpers

def get_state(db, task_id: int) -> dict:
    row = _row_task(db, task_id)
    if not row:
        raise TaskNotFound(task_id)
    return _jload(row["state_json"], {})


def mutate_state(db, task_id: int, mutator: Callable[[dict], Any], *,
                 event_type: str | None = None, event_message: str = "",
                 event_data: Any = None, event_level: str = "info",
                 in_tx: Callable[..., None] | None = None,
                 ts: str | None = None,
                 allow_terminal: bool = False) -> tuple[dict, Any]:
    """Read-modify-write ``tasks.state_json`` in one immediate transaction."""
    _ensure_schema(db)
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        if row["status"] in TERMINAL_STATUSES and not allow_terminal:
            raise TaskConflict(
                f"task {task_id} is already {row['status']}; terminal tasks "
                "cannot be modified by workers", code="TASK_TERMINAL",
                details={"task_id": int(task_id), "status": row["status"]})
        state = _jload(row["state_json"], {})
        result = mutator(state)
        if not isinstance(state, dict):
            raise TaskInvalid("task state must stay a JSON object")
        c.execute("UPDATE tasks SET state_json=?, updated_at=? WHERE id=?",
                  (canonical_json(state), ts or now_iso(), int(task_id)))
        if event_type:
            _insert_event_in_tx(c, int(task_id), event_type, event_message,
                                level=event_level, data=event_data, ts=ts)
        if in_tx is not None:
            in_tx(c, dict(row), state, result)
        return state, result


def update_state(db, task_id: int, state: dict, *, merge: bool = True) -> dict:
    _ensure_schema(db)
    if not isinstance(state, dict):
        raise TaskInvalid("state must be a JSON object")
    with db._immediate_tx() as c:
        row = c.execute("SELECT * FROM tasks WHERE id=?",
                        (int(task_id),)).fetchone()
        if not row:
            raise TaskNotFound(task_id)
        if row["status"] in TERMINAL_STATUSES:
            raise TaskConflict(
                f"task {task_id} is already {row['status']}; terminal tasks "
                "cannot be modified by workers", code="TASK_TERMINAL",
                details={"task_id": int(task_id), "status": row["status"]})
        base = _jload(row["state_json"], {}) if merge else {}
        new_state = {**base, **state} if merge else state
        c.execute("UPDATE tasks SET state_json=?, updated_at=? WHERE id=?",
                  (canonical_json(new_state), now_iso(), int(task_id)))
        return new_state


# ---------------------------------------------------------------- artifacts

def add_artifact(db, task_id: int, *, item_id: int | None = None,
                 kind: str = "other", scope: str = "task_temp",
                 label: str = "", path: Path | str | None = None,
                 sha256: str | None = None, size: int | None = None,
                 asset_id: str | None = None, link_id: int | None = None,
                 paper_id: int | None = None, state: str = "present",
                 dedupe: bool = True) -> dict:
    _ensure_schema(db)
    if scope not in ("task_temp", "manifest", "log", "report", "final_asset",
                     "backup"):
        raise TaskInvalid(f"invalid artifact scope {scope!r}")
    if state not in ("present", "missing", "cleaned"):
        raise TaskInvalid(f"invalid artifact state {state!r}")
    raw_path = ""
    path_norm = ""
    if path is not None and str(path) != "":
        p = Path(pathnorm.strip_long_prefix(str(path)))
        raw_path = str(path)
        path_norm = pathnorm.normalize_abs_path(raw_path) or raw_path.casefold()
        try:
            if size is None and p.is_file():
                size = p.stat().st_size
            if sha256 is None and p.is_file():
                sha256 = _sha256_file(p)
        except OSError:
            pass
    ts = now_iso()
    with db._immediate_tx() as c:
        if not c.execute("SELECT 1 FROM tasks WHERE id=?",
                         (int(task_id),)).fetchone():
            raise TaskNotFound(task_id)
        if dedupe and path_norm:
            ex = c.execute(
                "SELECT * FROM task_artifacts WHERE task_id=? AND scope=? "
                "AND kind=? AND label=? AND path_norm=?",
                (int(task_id), scope, kind, str(label or ""), path_norm)).fetchone()
            if ex:
                return serialize_artifact(ex)
        cur = c.execute(
            "INSERT INTO task_artifacts(task_id, item_id, kind, scope, label, "
            "path, path_norm, sha256, size, asset_id, link_id, paper_id, state, "
            "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(task_id), item_id, str(kind or "other")[:50], scope,
             str(label or "")[:200], raw_path, path_norm,
             str(sha256 or ""), int(size or 0), asset_id, link_id, paper_id,
             state, ts))
        row = c.execute("SELECT * FROM task_artifacts WHERE id=?",
                        (int(cur.lastrowid),)).fetchone()
        return serialize_artifact(row)


def list_artifacts(db, task_id: int,
                   *, include_missing: bool = True) -> list[dict]:
    _ensure_schema(db)
    if not db._conn.execute("SELECT 1 FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone():
        raise TaskNotFound(task_id)
    sql = "SELECT * FROM task_artifacts WHERE task_id=?"
    if not include_missing:
        sql += " AND state='present'"
    sql += " ORDER BY id"
    return [serialize_artifact(r) for r in db._conn.execute(
        sql, (int(task_id),)).fetchall()]


# -------------------------------------------------------------- result/events

def list_events(db, task_id: int, *, after_id: int = 0,
                limit: int = 200) -> list[dict]:
    _ensure_schema(db)
    if not db._conn.execute("SELECT 1 FROM tasks WHERE id=?",
                            (int(task_id),)).fetchone():
        raise TaskNotFound(task_id)
    lim = max(1, min(int(limit), 1000))
    rows = db._conn.execute(
        "SELECT * FROM task_events WHERE task_id=? AND id>? ORDER BY id ASC "
        "LIMIT ?", (int(task_id), int(after_id), lim)).fetchall()
    return [serialize_event(r) for r in rows]


def get_task_result(db, task_id: int) -> dict:
    task = get_task(db, int(task_id))
    artifacts = list_artifacts(db, int(task_id))
    result = dict(task.get("result") or {})
    result.setdefault("task_id", int(task_id))
    result.setdefault("status", task["status"])
    result.setdefault("artifacts", [
        {"id": a["id"], "kind": a["kind"], "scope": a["scope"],
         "label": a["label"], "path": a["path"], "state": a["state"],
         "asset_id": a.get("asset_id"), "link_id": a.get("link_id"),
         "paper_id": a.get("paper_id")}
        for a in artifacts])
    return {"task_id": int(task_id), "task_type": task["task_type"],
            "status": task["status"], "result": result,
            "artifacts": artifacts,
            "inspection_required": task["inspection_required"]}


# ------------------------------------------------ manifest / recovery / cancel

def _manifest_payload(db, task_id: int, *, status_override: str | None = None,
                      extra: dict | None = None) -> dict:
    row = _row_task(db, task_id)
    if not row:
        raise TaskNotFound(task_id)
    task = serialize_task(row)
    items = list_items(db, int(task_id))
    artifacts = list_artifacts(db, int(task_id))
    payload = {
        "manifest_version": 1,
        "kind": "literaturehub-task-manifest",
        "task_id": int(task_id),
        "task_type": task["task_type"],
        "status": status_override or task["status"],
        "inspection_required": bool(task["inspection_required"]),
        "requires_inspection": bool(task["requires_inspection"]),
        "created_at": task["created_at"],
        "finished_at": task.get("finished_at"),
        "generated_at": now_iso(),
        "params": task.get("params") or {},
        "result": task.get("result") or {},
        "state": task.get("state") or {},
        "legacy_job_id": task.get("legacy_job_id"),
        "retry_of_task_id": task.get("retry_of_task_id"),
        "items": [{
            "id": it["id"], "item_key": it["item_key"],
            "paper_id": it.get("paper_id"), "status": it["status"],
            "outcome": it.get("outcome"), "reason": it.get("reason"),
            "attempts": it.get("attempts"),
            "idempotency_key": it.get("idempotency_key"),
            "result": it.get("result") or {},
        } for it in items],
        "artifacts": [{
            "id": a["id"], "kind": a["kind"], "scope": a["scope"],
            "label": a["label"], "path": a["path"], "sha256": a["sha256"],
            "size": a["size"], "asset_id": a.get("asset_id"),
            "link_id": a.get("link_id"), "paper_id": a.get("paper_id"),
            "state": a["state"],
        } for a in artifacts],
    }
    if extra:
        payload.update(extra)
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2,
                         default=str)
        return _jload(redact(raw), {})
    except Exception:
        return payload


def write_manifest(db, task_id: int, root: Path | str, *,
                   status_override: str | None = None,
                   extra: dict | None = None) -> dict:
    payload = _manifest_payload(db, task_id, status_override=status_override,
                                extra=extra)
    path = task_manifest_path(root, task_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.tmp")
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2,
                          default=str)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return {"ok": True, "path": str(path), "sha256": _sha256_file(path),
                "size": path.stat().st_size, "payload": payload}
    except OSError as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "path": str(path)}


def recover_stale_tasks(db, root: Path | str, *,
                        current_boot_id: str = "",
                        active_task_ids: Iterable[int] = (),
                        is_worker_alive: Callable[[dict], bool] | None = None,
                        now: str | None = None) -> list[dict]:
    """Recover tasks whose lease expired and whose worker is confirmed dead.

    ``active_task_ids`` are local runtime handles (never preempted);
    ``is_worker_alive(task)`` is an optional cross-process check.  Every
    transition uses a conditional UPDATE on the old status/worker/lease, so
    repeated or concurrent recovery affects a task at most once and a live
    worker that renewed its lease is never preempted.  Never starts anything.
    """
    _ensure_schema(db)
    if db.read_only:
        return []
    ts = now or now_iso()
    active_local = {int(x) for x in active_task_ids}
    candidates = db._conn.execute(
        "SELECT * FROM tasks WHERE status IN ('running','awaiting_user') "
        "AND lease_until IS NOT NULL AND lease_until < ? ORDER BY id",
        (ts,)).fetchall()
    recovered: list[dict] = []
    for row in candidates:
        tid = int(row["id"])
        if tid in active_local:
            continue
        task = serialize_task(row)
        if is_worker_alive is not None:
            try:
                alive = is_worker_alive(task)
            except Exception:
                # An inconclusive liveness probe must never authorize
                # preempting a worker that may still be alive.
                continue
            if alive:
                continue
        old_status = row["status"]
        old_worker = row["worker_id"]
        old_lease = row["lease_until"]
        inspection_task = (bool(int(row["requires_inspection"] or 0))
                           or row["task_type"] in INSPECTION_TASK_TYPES)
        state = _jload(row["state_json"], {})
        if inspection_task:
            target = "interrupted"
            insp = 1
            item_from = ("queued", "running", "awaiting_user")
            item_to = "interrupted"
            item_outcome = "interrupted"
            cdp_state = state.get("cdp") if isinstance(state.get("cdp"), dict) else {}
            result = {"interrupted": True, "inspection_required": True,
                      "reason": "worker_lost_or_lease_expired",
                      "pending": cdp_state.get("pending"),
                      "previous_status": old_status}
            error_code = "TASK_INTERRUPTED"
            error_message = ("worker lost / lease expired; browser state "
                             "preserved for human inspection (not auto re-run)")
            ev_type, ev_msg = "task_interrupted", error_message
        elif (old_status == "awaiting_user" and row["awaiting_until"]
              and str(row["awaiting_until"]) < ts):
            target = "expired"
            insp = 0
            item_from = ("awaiting_user",)
            item_to = "expired"
            item_outcome = "expired"
            result = {"expired": True, "reason": "awaiting_user_timeout",
                      "previous_status": old_status}
            error_code = "TASK_EXPIRED"
            error_message = "awaiting_user timeout with no live worker"
            ev_type, ev_msg = "task_expired", error_message
        else:
            target = "interrupted"
            insp = 0
            item_from = ("running", "awaiting_user")
            item_to = "interrupted"
            item_outcome = "interrupted"
            result = {"interrupted": True, "reason": "worker_lost_or_lease_expired",
                      "previous_status": old_status}
            error_code = "TASK_INTERRUPTED"
            error_message = "worker lost / lease expired (queued items kept for explicit retry)"
            ev_type, ev_msg = "task_interrupted", error_message
        manifest = write_manifest(
            db, tid, root, status_override=target,
            extra={"result": result,
                   "recovery": {"previous_status": old_status,
                                "previous_worker": old_worker,
                                "previous_lease_until": old_lease}})
        ts_now = now_iso()
        with db._immediate_tx() as c:
            cur = c.execute(
                "UPDATE tasks SET status=?, inspection_required=?, "
                "awaiting_since=NULL, awaiting_until=NULL, lease_until=NULL, "
                "finished_at=?, updated_at=?, result_json=?, error_code=?, "
                "error_message=? WHERE id=? AND worker_id IS ? AND status=? "
                "AND lease_until IS ? AND lease_until < ?",
                (target, insp, ts_now, ts_now, canonical_json(result),
                 error_code, _sanitized_text(error_message, 2000), tid,
                 old_worker, old_status, old_lease, ts))
            if cur.rowcount != 1:
                continue
            placeholders = ",".join("?" for _ in item_from)
            c.execute(
                "UPDATE task_items SET status=?, outcome=?, reason=?, "
                "inspection_required=?, active=0, "
                "finished_at=COALESCE(finished_at, ?), updated_at=? "
                "WHERE task_id=? AND status IN (%s)" % placeholders,
                [item_to, item_outcome, _sanitized_text(error_message, 500),
                 1 if insp else 0, ts_now, ts_now, tid, *item_from])
            if target == "expired":
                c.execute("UPDATE task_items SET active=0, updated_at=? "
                          "WHERE task_id=? AND active=1", (ts_now, tid))
            else:
                c.execute("UPDATE task_items SET active=0, updated_at=? "
                          "WHERE task_id=? AND active=1", (ts_now, tid))
            if manifest.get("ok"):
                c.execute(
                    "INSERT OR IGNORE INTO task_artifacts(task_id, item_id, "
                    "kind, scope, label, path, path_norm, sha256, size, state, "
                    "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, None, "manifest", "manifest", "manifest.json",
                     manifest["path"],
                     pathnorm.normalize_abs_path(manifest["path"]) or manifest["path"],
                     manifest["sha256"], manifest["size"], "present", ts_now))
            _insert_event_in_tx(c, tid, ev_type, ev_msg, level="warn",
                                data={"status": target, "previous_status": old_status,
                                      "inspection_required": bool(insp),
                                      "manifest": manifest.get("path") if manifest.get("ok") else None})
            _sync_legacy_job(c, tid, "error" if target != "cancelled" else "done",
                             ev_msg)
        recovered.append({"task_id": tid, "status": target,
                          "previous_status": old_status,
                          "inspection_required": bool(insp),
                          "manifest_path": manifest.get("path") if manifest.get("ok") else None})
    return recovered


def force_cancel_due(db, root: Path | str, *,
                     grace_s: float | None = None,
                     now: str | None = None,
                     task_id: int | None = None) -> list[dict]:
    """Force-finish tasks whose cancellation grace period elapsed.

    A manifest is written BEFORE the status transition and preserved as an
    artifact.  Conditional UPDATEs ensure a late worker can never overwrite
    the terminal state.
    """
    _ensure_schema(db)
    if db.read_only:
        return []
    if grace_s is None:
        grace_s = CANCEL_GRACE_S
    ts = now or now_iso()
    cutoff = _minus(grace_s)
    sql = ("SELECT * FROM tasks WHERE status IN ('running','awaiting_user') "
           "AND cancel_requested=1 AND cancel_requested_at IS NOT NULL "
           "AND cancel_requested_at <= ?")
    args: list[Any] = [cutoff]
    if task_id is not None:
        sql += " AND id=?"
        args.append(int(task_id))
    rows = db._conn.execute(sql, args).fetchall()
    done: list[dict] = []
    for row in rows:
        tid = int(row["id"])
        result = {"cancelled": True, "forced_cancel": True,
                  "reason": "cancel_grace_elapsed",
                  "cancel_requested_at": row["cancel_requested_at"]}
        manifest = write_manifest(db, tid, root, status_override="cancelled",
                                  extra={"result": result,
                                         "forced_cancel": True})
        ts_now = now_iso()
        with db._immediate_tx() as c:
            cur = c.execute(
                "UPDATE tasks SET status='cancelled', finished_at=?, "
                "updated_at=?, lease_until=NULL, awaiting_since=NULL, "
                "awaiting_until=NULL, result_json=?, error_code=?, "
                "error_message=? WHERE id=? AND status IN "
                "('running','awaiting_user') AND cancel_requested=1 "
                "AND cancel_requested_at IS NOT NULL AND cancel_requested_at <= ?",
                (ts_now, ts_now, canonical_json(result), "CANCEL_TIMEOUT",
                 "cancellation grace elapsed; task force-finished (manifest kept)",
                 tid, cutoff))
            if cur.rowcount != 1:
                continue
            c.execute(
                "UPDATE task_items SET status='cancelled', "
                "outcome=CASE WHEN outcome='' OR outcome='queued' THEN "
                "'forced_cancel' ELSE outcome END, "
                "reason=CASE WHEN reason='' THEN '强制结束(取消超时)' ELSE reason END, "
                "active=0, finished_at=COALESCE(finished_at, ?), updated_at=? "
                "WHERE task_id=? AND status IN ('queued','running','awaiting_user')",
                (ts_now, ts_now, tid))
            c.execute("UPDATE task_items SET active=0, updated_at=? "
                      "WHERE task_id=? AND active=1", (ts_now, tid))
            if manifest.get("ok"):
                c.execute(
                    "INSERT OR IGNORE INTO task_artifacts(task_id, item_id, "
                    "kind, scope, label, path, path_norm, sha256, size, state, "
                    "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, None, "manifest", "manifest", "manifest.json",
                     manifest["path"],
                     pathnorm.normalize_abs_path(manifest["path"]) or manifest["path"],
                     manifest["sha256"], manifest["size"], "present", ts_now))
            _insert_event_in_tx(
                c, tid, "cancel_forced",
                "cancellation grace elapsed; force-finished with manifest kept",
                level="warn",
                data={"manifest": manifest.get("path") if manifest.get("ok") else None})
            _sync_legacy_job(c, tid, "done", "cancelled (forced, manifest kept)")
        done.append({"task_id": tid, "status": "cancelled",
                     "manifest_path": manifest.get("path") if manifest.get("ok") else None})
    return done


# ------------------------------------------------------------------ cleanup

def _is_strictly_inside(path: Path, root: Path) -> bool:
    """True only when *path* resolves strictly inside *root* with no link escape."""
    try:
        raw = Path(pathnorm.strip_long_prefix(str(path)))
        if not raw.is_absolute():
            return False
        rroot = Path(pathnorm.strip_long_prefix(str(root)))
        try:
            r_root = rroot.resolve(strict=False)
        except OSError:
            r_root = rroot.absolute()
        try:
            r_path = raw.resolve(strict=False)
        except OSError:
            r_path = raw.absolute()
        try:
            rel = r_path.relative_to(r_root)
        except ValueError:
            return False
        if str(rel) in ("", "."):
            return False
        # refuse symlinks / junctions along the segment we are about to delete
        cur = raw
        root_norm = str(raw)
        rroot_s = str(rroot)
        # walk from the raw path up to the raw task root
        try:
            raw_root = rroot.resolve(strict=False)
            rel_raw = raw.resolve(strict=False).relative_to(
                rroot.resolve(strict=False))
        except Exception:
            rel_raw = None
        if rel_raw is None:
            return False
        # check each component below the task root for link-ness
        probe = raw
        for _ in range(len(rel_raw.parts) + 1):
            try:
                if probe.is_symlink():
                    return False
                # Python 3.12 has is_junction; tolerate its absence
                j = getattr(probe, "is_junction", None)
                if callable(j) and j():
                    return False
            except OSError:
                return False
            if probe.parent == probe:
                break
            probe = probe.parent
        return True
    except Exception:
        return False


def cleanup_task(db, task_id: int, root: Path | str, *,
                 force: bool = False) -> dict:
    """Clean task-owned temp artifacts only (never manifests/assets/originals)."""
    _ensure_schema(db)
    tar = get_task(db, int(task_id))
    if tar["status"] in ACTIVE_STATUSES:
        raise TaskConflict(
            f"task {task_id} is still active ({tar['status']}); wait or cancel it first",
            code="TASK_ACTIVE", details={"status": tar["status"]})
    if tar["inspection_required"] and not force:
        raise TaskInspectionRequired(
            f"task {task_id} requires human inspection; pass force=true to clean "
            "its temporary files anyway (manifest is always kept)",
            details={"task_id": int(task_id)})
    temp_root = task_temp_root(root, int(task_id))
    artifacts = list_artifacts(db, int(task_id))
    cleaned: list[dict] = []
    missing: list[str] = []
    skipped: list[dict] = []
    rejected: list[dict] = []
    freed = 0
    for art in artifacts:
        if art["scope"] != "task_temp":
            skipped.append({"id": art["id"], "scope": art["scope"],
                            "reason": "not a task_temp artifact"})
            continue
        if art["state"] == "cleaned":
            continue
        raw = art.get("path") or ""
        if not raw:
            continue
        p = Path(pathnorm.strip_long_prefix(raw))
        if not _is_strictly_inside(p, temp_root):
            rejected.append({"id": art["id"], "path": raw,
                             "reason": "outside task temp root / link escape"})
            continue
        if not p.exists() and not p.is_symlink():
            with db.tx() as c:
                c.execute("UPDATE task_artifacts SET state='missing' WHERE id=?",
                          (art["id"],))
            missing.append(raw)
            continue
        if p.is_dir():
            rejected.append({"id": art["id"], "path": raw,
                             "reason": "directory artifacts are not deleted recursively"})
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        try:
            p.unlink()
            freed += size
            with db.tx() as c:
                c.execute("UPDATE task_artifacts SET state='cleaned' WHERE id=?",
                          (art["id"],))
            cleaned.append(raw)
        except OSError as e:
            rejected.append({"id": art["id"], "path": raw,
                             "reason": f"{type(e).__name__}: {e}"})
    # prune empty directories strictly inside the task temp root (never root itself
    # via rmtree; no links followed)
    removed_dirs: list[str] = []
    try:
        if temp_root.is_dir():
            for cur_dir, dirs, files in os.walk(temp_root, topdown=False,
                                                followlinks=False):
                cd = Path(cur_dir)
                if cd == temp_root.resolve() or cd == temp_root:
                    continue
                try:
                    if not any(cd.iterdir()):
                        cd.rmdir()
                        removed_dirs.append(str(cd))
                except OSError:
                    pass
            try:
                if not any(temp_root.iterdir()):
                    temp_root.rmdir()
                    removed_dirs.append(str(temp_root))
            except OSError:
                pass
    except OSError:
        pass
    out = {"ok": True, "task_id": int(task_id), "cleaned": cleaned,
           "missing": missing, "skipped": skipped, "rejected": rejected,
           "freed_bytes": freed, "removed_dirs": removed_dirs,
           "force": bool(force)}
    try:
        append_event(db, int(task_id), "cleanup",
                     f"cleanup: cleaned={len(cleaned)} missing={len(missing)} "
                     f"rejected={len(rejected)} freed={freed}",
                     data={"cleaned": len(cleaned), "missing": len(missing),
                           "rejected": len(rejected), "force": bool(force)})
    except Exception:
        pass
    return out


def list_active_tasks(db, *, task_type: str | None = None) -> list[dict]:
    _ensure_schema(db)
    sql = ("SELECT * FROM tasks WHERE status IN ('queued','running','awaiting_user')")
    args: list[Any] = []
    if task_type:
        sql += " AND task_type=?"
        args.append(str(task_type))
    sql += " ORDER BY id"
    return [serialize_task(r) for r in db._conn.execute(sql, args).fetchall()]


def active_conflicts(db, *, task_type: str, paper_ids: Iterable[int]) -> list[dict]:
    _ensure_schema(db)
    pids = sorted({int(p) for p in paper_ids})
    if not pids:
        return []
    placeholders = ",".join("?" for _ in pids)
    rows = db._conn.execute(
        "SELECT ti.paper_id, t.id AS task_id, t.status "
        "FROM task_items ti JOIN tasks t ON t.id=ti.task_id "
        "WHERE ti.task_type=? AND ti.active=1 AND ti.paper_id IN (%s) "
        "AND t.status IN ('queued','running','awaiting_user')" % placeholders,
        [str(task_type), *pids]).fetchall()
    return [{"paper_id": int(r["paper_id"]), "task_id": int(r["task_id"]),
             "status": r["status"]} for r in rows]


__all__ = [name for name in dir() if not name.startswith("_")]
