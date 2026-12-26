"""Database operations for tool confirmation requests & append-only invocations.

Only the SHA-256 hash of an execution ticket is stored.  ``tool_invocations``
is append-only (SQLite triggers reject UPDATE/DELETE).  Request bodies can
never set caller/credential/source fields: callers pass server-side principals.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ..ai_tools.errors import ToolError
from ..logging_utils import redact

REQUEST_STATUSES = ("pending_confirmation", "approved", "executed", "rejected",
                    "expired", "revoked")
CONFIRMATION_SOURCES = ("local-ui", "cli-tty", "api-headless")
INVOCATION_OUTCOMES = ("succeeded", "failed", "denied")

_REQUIRED_TABLES = ("tool_requests", "tool_invocations")


def _fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return _fmt(datetime.now(timezone.utc))


def future_iso(seconds: float) -> str:
    return _fmt(datetime.now(timezone.utc) + timedelta(seconds=float(seconds)))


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


def ensure_schema(db) -> None:
    try:
        rows = db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('tool_requests','tool_invocations')").fetchall()
        names = {str(r[0]) for r in rows}
        trg = {str(r[0]) for r in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN "
            "('tool_invocations_no_update','tool_invocations_no_delete')")}
    except Exception as e:
        raise ToolError("TOOL_SCHEMA_MIGRATION_REQUIRED",
                        f"tool tables are unavailable: {type(e).__name__}: {e}",
                        status_code=409) from e
    if set(_REQUIRED_TABLES) - names or len(trg) < 2:
        raise ToolError(
            "TOOL_SCHEMA_MIGRATION_REQUIRED",
            "AI tool confirmation tables are missing; run `lithub migrate "
            "--check` then `lithub migrate --apply` (backup first)",
            status_code=409,
            details={"missing": sorted(set(_REQUIRED_TABLES) - names)})


def serialize_request(row: Any, *, include_hash: bool = False) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["preview"] = _jload(d.pop("preview_json", "{}"), {})
    if not include_hash:
        d.pop("execution_token_hash", None)
    return d


def serialize_invocation(row: Any) -> dict:
    d = dict(row)
    d["args_summary"] = _jload(d.pop("args_summary_json", "{}"), {})
    d["result_summary"] = _jload(d.pop("result_summary_json", "{}"), {})
    return d


def get_request_raw(db, request_id: str) -> dict | None:
    ensure_schema(db)
    row = db._conn.execute("SELECT * FROM tool_requests WHERE request_id=?",
                           (str(request_id),)).fetchone()
    return serialize_request(row, include_hash=True)


def get_request(db, request_id: str) -> dict | None:
    return serialize_request(get_request_raw(db, request_id))


def find_by_idempotency(db, *, caller_id: str, tool_name: str,
                        idempotency_key: str) -> dict | None:
    ensure_schema(db)
    row = db._conn.execute(
        "SELECT * FROM tool_requests WHERE caller_id=? AND tool_name=? AND "
        "idempotency_key=?", (str(caller_id), str(tool_name),
                              str(idempotency_key))).fetchone()
    return serialize_request(row, include_hash=True)


def create_request(db, *, tool_name: str, canonical_args_json: str,
                   canonical_args_hash: str, caller_id: str,
                   credential_type: str, preview: dict, expires_at: str,
                   boot_id: str, idempotency_key: str | None = None,
                   created_at: str | None = None) -> tuple[dict, bool]:
    ensure_schema(db)
    ts = created_at or now_iso()
    request_id = "tr_" + uuid.uuid4().hex
    preview_json = json.dumps(preview or {}, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"), default=str)
    ikey = (str(idempotency_key).strip() if idempotency_key else "") or None
    try:
        with db._immediate_tx() as c:
            if ikey:
                ex = c.execute(
                    "SELECT * FROM tool_requests WHERE caller_id=? AND "
                    "tool_name=? AND idempotency_key=?",
                    (str(caller_id), str(tool_name), ikey)).fetchone()
                if ex is not None:
                    if str(ex["canonical_args_hash"]) == str(canonical_args_hash):
                        return serialize_request(ex, include_hash=True), True
                    raise ToolError(
                        "TOOL_IDEMPOTENCY_CONFLICT",
                        f"idempotency key {ikey!r} was already used for "
                        f"{tool_name!r} with different parameters",
                        status_code=409,
                        details={"request_id": ex["request_id"],
                                 "tool_name": tool_name})
            c.execute(
                "INSERT INTO tool_requests(request_id, tool_name, "
                "canonical_args_json, canonical_args_hash, caller_id, "
                "credential_type, status, preview_json, expires_at, boot_id, "
                "idempotency_key, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, str(tool_name), canonical_args_json,
                 str(canonical_args_hash), str(caller_id),
                 str(credential_type), "pending_confirmation", preview_json,
                 str(expires_at), str(boot_id), ikey, ts, ts))
            row = c.execute("SELECT * FROM tool_requests WHERE request_id=?",
                            (request_id,)).fetchone()
            return serialize_request(row, include_hash=True), False
    except sqlite3.IntegrityError as e:
        if ikey:
            ex = db._conn.execute(
                "SELECT * FROM tool_requests WHERE caller_id=? AND tool_name=? "
                "AND idempotency_key=?",
                (str(caller_id), str(tool_name), ikey)).fetchone()
            if ex is not None:
                if str(ex["canonical_args_hash"]) == str(canonical_args_hash):
                    return serialize_request(ex, include_hash=True), True
                raise ToolError(
                    "TOOL_IDEMPOTENCY_CONFLICT",
                    "idempotency conflict", status_code=409,
                    details={"request_id": ex["request_id"],
                             "tool_name": tool_name}) from e
        raise ToolError("TOOL_REQUEST_CONFLICT",
                        f"tool request integrity conflict: {e}",
                        status_code=409) from e


def mark_expired(db, request_id: str) -> dict | None:
    ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        c.execute(
            "UPDATE tool_requests SET status='expired', "
            "execution_token_hash=NULL, updated_at=? "
            "WHERE request_id=? AND status IN ('pending_confirmation','approved') "
            "AND expires_at <= ?", (ts, str(request_id), ts))
        row = c.execute("SELECT * FROM tool_requests WHERE request_id=?",
                        (str(request_id),)).fetchone()
        return serialize_request(row, include_hash=True)


def confirm_request(db, request_id: str, *, decision: str,
                    confirmation_source: str, confirmed_by: str,
                    executor_caller_id: str | None = None,
                    execution_token_hash: str | None = None,
                    proof_id: str | None = None,
                    boot_id: str, reason: str = "") -> dict | None:
    """Conditionally move pending_confirmation -> approved/rejected."""
    ensure_schema(db)
    if decision not in ("approve", "reject"):
        raise ToolError("TOOL_INVALID_DECISION",
                        "decision must be approve or reject", status_code=422)
    if confirmation_source not in CONFIRMATION_SOURCES:
        raise ToolError("TOOL_INVALID_SOURCE",
                        f"invalid confirmation source {confirmation_source!r}",
                        status_code=400)
    ts = now_iso()
    with db._immediate_tx() as c:
        if decision == "approve":
            cur = c.execute(
                "UPDATE tool_requests SET status='approved', "
                "confirmation_source=?, confirmed_by=?, executor_caller_id=?, "
                "execution_token_hash=?, confirmation_proof_id=?, confirmed_at=?, "
                "updated_at=? WHERE request_id=? AND status='pending_confirmation' "
                "AND boot_id=? AND expires_at > ?",
                (confirmation_source, str(confirmed_by),
                 str(executor_caller_id or confirmed_by),
                 str(execution_token_hash or ""), proof_id, ts, ts,
                 str(request_id), str(boot_id), ts))
        else:
            cur = c.execute(
                "UPDATE tool_requests SET status='rejected', "
                "confirmation_source=?, confirmed_by=?, rejected_at=?, "
                "reject_reason=?, execution_token_hash=NULL, updated_at=? "
                "WHERE request_id=? AND status='pending_confirmation' "
                "AND boot_id=? AND expires_at > ?",
                (confirmation_source, str(confirmed_by), ts,
                 redact(str(reason or ""))[:500], ts, str(request_id),
                 str(boot_id), ts))
        if cur.rowcount != 1:
            return None
        row = c.execute("SELECT * FROM tool_requests WHERE request_id=?",
                        (str(request_id),)).fetchone()
        return serialize_request(row, include_hash=True)


def revoke_request_if_boot_mismatch(db, request_id: str,
                                    boot_id: str) -> bool:
    """Conditionally revoke an unfinished request owned by an older boot."""
    ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        cur = c.execute(
            "UPDATE tool_requests SET status='revoked', revoked_at=?, "
            "execution_token_hash=NULL, updated_at=? WHERE request_id=? "
            "AND boot_id<>? AND status IN "
            "('pending_confirmation','approved')",
            (ts, ts, str(request_id), str(boot_id)))
        return cur.rowcount == 1


def consume_approved_request(db, request_id: str, *,
                             executor_caller_id: str,
                             canonical_args_hash: str,
                             execution_token_hash: str,
                             boot_id: str) -> bool:
    """Atomically consume an approved request (one-time execution ticket)."""
    ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        cur = c.execute(
            "UPDATE tool_requests SET status='executed', executed_at=?, "
            "updated_at=? WHERE request_id=? AND status='approved' AND "
            "boot_id=? AND executor_caller_id=? AND canonical_args_hash=? AND "
            "execution_token_hash=? AND expires_at > ?",
            (ts, ts, str(request_id), str(boot_id),
             str(executor_caller_id), str(canonical_args_hash),
             str(execution_token_hash), ts))
        if cur.rowcount == 1:
            return True
        # Treat a ticket whose TTL ran out as expired (never silently usable).
        c.execute(
            "UPDATE tool_requests SET status='expired', execution_token_hash=NULL, "
            "updated_at=? WHERE request_id=? AND status='approved' AND "
            "expires_at <= ?", (ts, str(request_id), ts))
        return False


def reload_request(db, request_id: str) -> dict | None:
    return get_request_raw(db, request_id)


def list_requests(db, *, status: str | None = None,
                  caller_id: str | None = None, limit: int = 100) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM tool_requests"
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(str(status))
    if caller_id:
        where.append("caller_id=?")
        args.append(str(caller_id))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, request_id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    return [serialize_request(r) for r in db._conn.execute(sql, args).fetchall()]


def revoke_stale_requests(db, boot_id: str) -> list[str]:
    """Revoke every unfinished request (service restart invalidated them)."""
    ensure_schema(db)
    ts = now_iso()
    with db._immediate_tx() as c:
        rows = c.execute(
            "SELECT request_id FROM tool_requests WHERE status IN "
            "('pending_confirmation','approved')").fetchall()
        ids = [str(r["request_id"]) for r in rows]
        if ids:
            c.execute(
                "UPDATE tool_requests SET status='revoked', revoked_at=?, "
                "execution_token_hash=NULL, updated_at=? WHERE status IN "
                "('pending_confirmation','approved')", (ts, ts))
    return ids


def insert_invocation(db, *, request_id: str | None, tool_name: str,
                      caller_id: str, credential_type: str,
                      confirmation_source: str | None, args_hash: str,
                      args_summary: dict, outcome: str,
                      error_code: str = "", error_message: str = "",
                      result_summary: dict | None = None, duration_ms: int = 0,
                      boot_id: str) -> dict:
    ensure_schema(db)
    if outcome not in INVOCATION_OUTCOMES:
        raise ToolError("TOOL_INVOCATION_INVALID",
                        f"invalid invocation outcome {outcome!r}",
                        status_code=400)
    ts = now_iso()
    invocation_id = "ti_" + uuid.uuid4().hex
    err_msg = redact(str(error_message or ""))[:1000]
    args_json = json.dumps(args_summary or {}, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"), default=str)
    res_json = json.dumps(result_summary or {}, ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"), default=str)
    with db._immediate_tx() as c:
        c.execute(
            "INSERT INTO tool_invocations(invocation_id, request_id, tool_name, "
            "caller_id, credential_type, confirmation_source, args_hash, "
            "args_summary_json, outcome, error_code, error_message, "
            "result_summary_json, duration_ms, boot_id, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (invocation_id, request_id, str(tool_name), str(caller_id),
             str(credential_type), confirmation_source, str(args_hash),
             args_json, outcome, str(error_code or "")[:120], err_msg,
             res_json, int(duration_ms), str(boot_id), ts))
        row = c.execute("SELECT * FROM tool_invocations WHERE invocation_id=?",
                        (invocation_id,)).fetchone()
        return serialize_invocation(row)


def list_invocations(db, *, request_id: str | None = None,
                     tool_name: str | None = None,
                     limit: int = 100) -> list[dict]:
    ensure_schema(db)
    sql = "SELECT * FROM tool_invocations"
    where, args = [], []
    if request_id is not None:
        where.append("request_id=?")
        args.append(str(request_id))
    if tool_name:
        where.append("tool_name=?")
        args.append(str(tool_name))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at ASC, invocation_id ASC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    return [serialize_invocation(r) for r in db._conn.execute(sql, args).fetchall()]


def latest_invocation(db, request_id: str) -> dict | None:
    rows = list_invocations(db, request_id=request_id, limit=1000)
    return rows[-1] if rows else None
