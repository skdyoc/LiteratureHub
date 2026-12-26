"""AI tool execution + preview/confirm/execute confirmation flow (2.0-b2).

Three phases (paired with ``lithub.services.tooling``):

* ``preview``: validates/normalizes arguments, enforces the live
  ``ai_tools.*`` settings and stores a pending request (no business side
  effects, 10 minute expiry);
* ``confirm``: policy-checked (``human`` -> local-ui or cli-tty only;
  ``headless`` -> authenticated external caller with tools:write+confirm
  self-confirms, source ``api-headless``; ``always_preview`` -> all tools
  preview first and confirm conservatively like human), issues a one-time
  execution token whose hash is stored;
* ``execute``: verifies request id + ticket + canonical args hash + caller +
  boot_id + expiry + unused, atomically consumes the ticket, then runs the
  tool and appends an audit row to ``tool_invocations``.

Never trust caller/credential/source fields from request bodies: all come
from the authenticated principal and server-side registries.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import settings as settings_mod
from ..logging_utils import redact
from ..services import papers as papers_service
from ..services import tasks as tasks_service
from ..services import tooling as tooling_service
from .errors import ToolError
from .registry import ToolContext, ToolSpec, all_tools, describe, get as get_spec

REQUEST_TTL_S = 600.0
TOKEN_PREFIX = "lh_tkt_"
MAX_AUDIT_JSON = 4000
MAX_ARGS_PREVIEW = 4000


def policy(cfg) -> dict:
    """Live ai_tools switch values (read from config on every call)."""
    allow = settings_mod.value(
        cfg, settings_mod.builtin("ai_tools.allow_batch_actions"))
    max_items = settings_mod.value(
        cfg, settings_mod.builtin("ai_tools.batch_max_items"))
    mode = settings_mod.value(
        cfg, settings_mod.builtin("ai_tools.confirmation_mode"))
    if mode not in ("human", "headless", "always_preview"):
        mode = "human"
    try:
        max_items = int(max_items)
    except (TypeError, ValueError):
        max_items = 50
    return {"allow_batch_actions": bool(allow),
            "batch_max_items": max(1, min(1000, max_items)),
            "confirmation_mode": mode}


def canonical_json(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as e:
        raise ToolError("invalid_arguments",
                        f"arguments are not valid JSON: {e}", status_code=422)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _expired(ts: str) -> bool:
    dt = _parse_iso(ts)
    return bool(dt is not None and dt <= _now())


# --------------------------------------------------------------- validation

def _is_number(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and not (isinstance(v, float) and (math.isnan(v) or math.isinf(v))))


def _check_type(t: str, value: Any) -> bool:
    if t == "null":
        return value is None
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return _is_number(value)
    if t == "string":
        return isinstance(value, str)
    if t == "array":
        return isinstance(value, list)
    if t == "object":
        return isinstance(value, dict)
    return False


def _invalid(path: str, msg: str) -> ToolError:
    return ToolError("invalid_arguments", f"{path}: {msg}", status_code=422,
                     details={"path": path, "reason": msg})


def validate_value(schema: dict, value: Any, path: str = "$") -> Any:
    if not isinstance(schema, dict):
        return value
    if "oneOf" in schema:
        matches = 0
        last_err: ToolError | None = None
        for sub in schema["oneOf"]:
            try:
                validate_value(sub, value, path)
                matches += 1
            except ToolError as e:
                last_err = e
        if matches != 1:
            if matches == 0:
                raise ToolError(
                    "invalid_arguments",
                    f"{path}: value does not match any allowed shape"
                    + (f" ({last_err})" if last_err else ""),
                    status_code=422,
                    details={"path": path, "reason": "oneOf mismatch"})
            raise _invalid(path, "value matches more than one allowed shape")
        return value
    if "anyOf" in schema:
        for sub in schema["anyOf"]:
            try:
                validate_value(sub, value, path)
                return value
            except ToolError:
                continue
        raise _invalid(path, "value does not match any allowed shape")
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_check_type(x, value) for x in types):
            raise _invalid(path, f"expected {'|'.join(types)}, got "
                                 f"{type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise _invalid(path, f"must be one of {schema['enum']!r}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise _invalid(path, f"string shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise _invalid(path, f"string longer than {schema['maxLength']}")
    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            raise _invalid(path, f"must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise _invalid(path, f"must be <= {schema['maximum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise _invalid(path, f"array needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise _invalid(path, f"array allows at most {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(value):
                validate_value(schema["items"], item, f"{path}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        req = schema.get("required") or []
        for key in req:
            if key not in value:
                raise _invalid(path, f"missing required property {key!r}")
        if "minProperties" in schema and len(value) < int(schema["minProperties"]):
            raise _invalid(path, f"needs at least {schema['minProperties']} properties")
        if "maxProperties" in schema and len(value) > int(schema["maxProperties"]):
            raise _invalid(path, f"allows at most {schema['maxProperties']} properties")
        addl = schema.get("additionalProperties", True)
        for key, v in value.items():
            if key in props:
                validate_value(props[key], v, f"{path}.{key}")
            elif addl is False:
                raise _invalid(f"{path}.{key}", "unknown property")
            elif isinstance(addl, dict):
                validate_value(addl, v, f"{path}.{key}")
    return value


# ------------------------------------------------------------ sanitize/audit

def _mask_key(key: str) -> bool:
    k = str(key).lower()
    return any(t in k for t in ("token", "secret", "password", "authorization",
                                "api_key", "credential", "ticket"))


def sanitize_value(value: Any, *, max_str: int = 500, depth: int = 0) -> Any:
    if depth > 8:
        return "..."
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact(value)[:max_str]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= 80:
                out["..."] = "truncated"
                break
            ks = str(k)
            out[ks] = "***" if _mask_key(ks) else sanitize_value(
                v, max_str=max_str, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        vals = list(value)
        out = [sanitize_value(v, max_str=max_str, depth=depth + 1)
               for v in vals[:80]]
        if len(vals) > 80:
            out.append("...")
        return out
    return redact(str(value))[:max_str]


def audit_summary(value: Any, *, max_chars: int = MAX_AUDIT_JSON) -> dict:
    cleaned = sanitize_value(value if value is not None else {}, max_str=400)
    try:
        text = json.dumps(cleaned, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), default=str)
    except Exception:
        text = "{}"
    if len(text) > max_chars:
        return {"truncated": True, "preview": text[: max(0, max_chars - 64)]}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return {"value": text[:max_chars]}


def _truncate_result(result: Any, limit: int) -> Any:
    try:
        text = canonical_json(result)
    except ToolError:
        text = str(result)
    if len(text) <= limit:
        return result
    return {"truncated": True, "original_chars": len(text),
            "preview": text[: max(0, limit - 100)]}


# --------------------------------------------------------------- contexts

def tool_context(ctx, principal: dict, request_id: str | None = None) -> ToolContext:
    return ToolContext(ctx=ctx, cfg=ctx.cfg, db=ctx.require_db(),
                       manager=ctx.task_manager, principal=principal,
                       request_id=request_id)


def _ensure_writable(ctx) -> None:
    if getattr(ctx, "read_only", False) or getattr(ctx.db, "read_only", False):
        raise ToolError(
            "tool_read_only_mode",
            "tool execution/confirmation requires a writable service context",
            status_code=409)
    tooling_service.ensure_schema(ctx.db)


def _has_scope(principal: dict | None, scope: str) -> bool:
    return bool(principal) and scope in (principal.get("scopes") or [])


def _require_scope(principal: dict, spec: ToolSpec) -> None:
    need = "tools:read" if spec.read_only else "tools:write"
    if not _has_scope(principal, need):
        raise ToolError(
            "insufficient_scope",
            f"credential lacks required scope: {need}", status_code=403,
            details={"required": need,
                     "scopes": list(principal.get("scopes") or [])})


def _check_principal(principal: dict | None) -> dict:
    if not principal or not principal.get("client_id"):
        raise ToolError("auth_required", "authenticated principal required",
                        status_code=401)
    return principal


# ---------------------------------------------------------- payload prepare

def prepare_payload(spec: ToolSpec, raw_args: Any, batch_items: Any = None,
                    *, cfg, check_batch: bool = True) -> dict:
    """Validate/normalize single or batch arguments (shared by all phases)."""
    raw = {} if raw_args is None else raw_args
    items: list[Any] | None = None
    if batch_items is not None:
        if isinstance(raw, dict) and raw:
            raise ToolError("invalid_arguments",
                            "batch cannot be combined with top-level arguments",
                            status_code=422)
        items = batch_items
    elif isinstance(raw, dict) and "batch" in raw:
        if len(raw) != 1:
            raise ToolError("invalid_arguments",
                            "batch cannot be combined with other arguments",
                            status_code=422)
        items = raw.get("batch")
    elif not isinstance(raw, dict):
        raise ToolError("invalid_arguments",
                        "arguments must be a JSON object", status_code=422)

    if items is None:
        validate_value(spec.input_schema, raw, "$")
        payload = raw
        is_batch = False
        item_list: list[dict] = []
    else:
        if not spec.batch_allowed:
            raise ToolError("invalid_arguments",
                            f"tool {spec.name!r} does not support batch mode",
                            status_code=422)
        if check_batch:
            pol = policy(cfg)
            if not pol["allow_batch_actions"]:
                raise ToolError(
                    "batch_disabled",
                    "batch actions are disabled by ai_tools.allow_batch_actions",
                    status_code=400,
                    details={"allow_batch_actions": False})
            if not isinstance(items, list):
                raise ToolError("invalid_arguments", "batch must be an array",
                                status_code=422)
            if not items:
                raise ToolError("invalid_arguments", "batch must not be empty",
                                status_code=422)
            if len(items) > pol["batch_max_items"]:
                raise ToolError(
                    "batch_too_large",
                    f"batch has {len(items)} items; ai_tools.batch_max_items "
                    f"allows at most {pol['batch_max_items']}",
                    status_code=400,
                    details={"count": len(items),
                             "max": pol["batch_max_items"]})
        if not isinstance(items, list) or not items:
            raise ToolError("invalid_arguments",
                            "batch must be a non-empty array", status_code=422)
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                raise ToolError("invalid_arguments",
                                f"$.batch[{i}]: must be an object",
                                status_code=422,
                                details={"path": f"$.batch[{i}]"})
            validate_value(spec.input_schema, item, f"$.batch[{i}]")
        item_list = list(items)
        payload = {"batch": item_list}
        is_batch = True
    text = canonical_json(payload)
    return {"payload": payload, "canonical_json": text,
            "canonical_hash": _sha256(text), "is_batch": is_batch,
            "items": item_list, "count": len(item_list) if is_batch else 1}


def _preview_body(spec: ToolSpec, prepared: dict, cfg) -> dict:
    pol = policy(cfg)
    preview_args = sanitize_value(prepared["payload"], max_str=400)
    try:
        arg_text = canonical_json(preview_args)
        if len(arg_text) > MAX_ARGS_PREVIEW:
            preview_args = {"truncated": True,
                            "preview": arg_text[:MAX_ARGS_PREVIEW - 64]}
    except ToolError:
        preview_args = {"preview": str(preview_args)[:MAX_ARGS_PREVIEW]}
    return {
        "tool": spec.name,
        "title": spec.title,
        "description": spec.description,
        "read_only": spec.read_only,
        "mutating": spec.mutating,
        "destructive": spec.destructive,
        "batch": bool(prepared["is_batch"]),
        "items_count": prepared["count"],
        "arguments": preview_args,
        "arguments_hash": prepared["canonical_hash"],
        "requires_confirmation": True,
        "confirmation_mode": pol["confirmation_mode"],
        "side_effects": list(spec.side_effects),
        "external_sources": list(spec.external_sources),
        "reversible": spec.name in ("undo_merge", "merge_papers"),
        "note": "preview only - no side effects performed",
    }


def _request_response(raw: dict, *, reused: bool = False) -> dict:
    d = {k: v for k, v in dict(raw).items()
         if k not in ("execution_token_hash", "preview_json")}
    if "preview" not in d and "preview_json" in raw:
        try:
            d["preview"] = json.loads(raw["preview_json"] or "{}")
        except Exception:
            d["preview"] = {}
    d["reused"] = bool(reused)
    return d


# ------------------------------------------------------------ preview/call

def _create_request(ctx, principal: dict, spec: ToolSpec, prepared: dict,
                    idempotency_key: str | None) -> dict:
    tooling_service.ensure_schema(ctx.db)
    pol = policy(ctx.cfg)
    expires_at = _iso(_now() + timedelta(seconds=REQUEST_TTL_S))
    preview = _preview_body(spec, prepared, ctx.cfg)
    raw, reused = tooling_service.create_request(
        ctx.db, tool_name=spec.name,
        canonical_args_json=prepared["canonical_json"],
        canonical_args_hash=prepared["canonical_hash"],
        caller_id=str(principal["client_id"]),
        credential_type=str(principal.get("credential_type") or "external_client"),
        preview=preview, expires_at=expires_at, boot_id=str(ctx.boot_id),
        idempotency_key=(str(idempotency_key).strip()
                         if idempotency_key else None))
    # mark expired lazily for read responses
    if raw["status"] in ("pending_confirmation", "approved") and \
            _expired(raw["expires_at"]):
        if not getattr(ctx, "read_only", False):
            raw = tooling_service.mark_expired(ctx.db, raw["request_id"]) or raw
    resp = _request_response(raw, reused=reused)
    resp.setdefault("requires_confirmation", True)
    resp.setdefault("confirmation_mode", pol["confirmation_mode"])
    if resp.get("status") == "pending_confirmation":
        resp["next_step"] = "confirm"
    return resp


def preview_tool(ctx, principal: dict, tool_name: str, raw_args: Any = None,
                 *, batch: list | None = None,
                 idempotency_key: str | None = None) -> dict:
    _ensure_writable(ctx)
    principal = _check_principal(principal)
    spec = get_spec(tool_name)
    if spec is None:
        raise ToolError("tool_not_found", f"unknown tool {tool_name!r}",
                        status_code=404)
    _require_scope(principal, spec)
    prepared = prepare_payload(spec, raw_args, batch, cfg=ctx.cfg)
    return _create_request(ctx, principal, spec, prepared, idempotency_key)


def call_tool(ctx, principal: dict, tool_name: str, raw_args: Any = None,
              *, batch: list | None = None,
              idempotency_key: str | None = None) -> dict:
    _ensure_writable(ctx)
    principal = _check_principal(principal)
    spec = get_spec(tool_name)
    if spec is None:
        raise ToolError("tool_not_found", f"unknown tool {tool_name!r}",
                        status_code=404)
    _require_scope(principal, spec)
    prepared = prepare_payload(spec, raw_args, batch, cfg=ctx.cfg)
    pol = policy(ctx.cfg)
    needs_confirm = (pol["confirmation_mode"] == "always_preview"
                     or not spec.read_only)
    if needs_confirm:
        return _create_request(ctx, principal, spec, prepared, idempotency_key)
    # direct read-only execution (audited with request_id = NULL)
    tctx = tool_context(ctx, principal)
    if prepared["is_batch"]:
        return _execute_batch_direct(tctx, spec, prepared, None, None)
    result, inv_id, duration = _execute_single(tctx, spec,
                                               prepared["payload"], None, None,
                                               prepared["canonical_hash"])
    return {"status": "executed", "tool_name": spec.name,
            "request_id": None, "invocation_id": inv_id,
            "duration_ms": duration,
            "confirmation_source": None,
            "result": _truncate_result(result, spec.max_output_chars)}


# ------------------------------------------------------------ execution

def _run_with_timeout(spec: ToolSpec, tctx: ToolContext, args: dict) -> tuple[Any, int]:
    box: dict[str, Any] = {}
    start = time.time()

    def target() -> None:
        try:
            box["result"] = spec.handler(tctx, args) if spec.handler else {}
        except BaseException as e:  # noqa: BLE001 - relayed to caller thread
            box["error"] = e

    th = threading.Thread(target=target, daemon=True,
                          name=f"tool-{spec.name}-{uuid.uuid4().hex[:6]}")
    th.start()
    # Mutating handlers must never outlive the request and keep writing after
    # a timeout response. They are required to enqueue durable tasks, so wait
    # for their short enqueue transaction. Read-only handlers may use the
    # bounded timeout because they cannot mutate the library.
    th.join(None if not spec.read_only else float(spec.timeout_s))
    duration = int((time.time() - start) * 1000)
    if th.is_alive():
        raise ToolError("tool_timeout",
                        f"tool {spec.name!r} exceeded {spec.timeout_s:g}s",
                        status_code=504,
                        details={"timeout_s": spec.timeout_s})
    if "error" in box:
        e = box["error"]
        if isinstance(e, ToolError):
            raise e
        if isinstance(e, tasks_service.TaskError):
            raise ToolError(e.code or "task_error", str(e),
                            status_code=e.status_code, details=e.details)
        if isinstance(e, papers_service.PaperNotFound):
            raise ToolError("paper_not_found", str(e), status_code=404)
        if isinstance(e, PermissionError):
            raise ToolError("permission_denied", str(e), status_code=403)
        if isinstance(e, (ValueError, KeyError)):
            raise ToolError("invalid_arguments",
                            f"{type(e).__name__}: {e}", status_code=422)
        raise ToolError("tool_failed",
                        f"{type(e).__name__}: {e}", status_code=500)
    return box.get("result", {}), duration


def _record_invocation(db, *, request_id: str | None, spec: ToolSpec,
                       principal: dict, confirmation_source: str | None,
                       args_hash: str, args: Any, outcome: str,
                       error_code: str = "", error_message: str = "",
                       result: Any = None, duration_ms: int = 0,
                       boot_id: str) -> str:
    inv = tooling_service.insert_invocation(
        db, request_id=request_id, tool_name=spec.name,
        caller_id=str(principal["client_id"]),
        credential_type=str(principal.get("credential_type") or "external_client"),
        confirmation_source=confirmation_source, args_hash=args_hash,
        args_summary=audit_summary(args), outcome=outcome,
        error_code=error_code, error_message=error_message,
        result_summary=audit_summary(result), duration_ms=int(duration_ms),
        boot_id=str(boot_id))
    return inv["invocation_id"]


def _execute_single(tctx: ToolContext, spec: ToolSpec, args: dict,
                    request_id: str | None, confirmation_source: str | None,
                    args_hash: str) -> tuple[Any, str, int]:
    try:
        result, duration = _run_with_timeout(spec, tctx, args)
    except ToolError as e:
        duration = 0
        _record_invocation(
            tctx.db, request_id=request_id, spec=spec, principal=tctx.principal,
            confirmation_source=confirmation_source, args_hash=args_hash,
            args=args, outcome="denied" if e.status_code in (401, 403) else "failed",
            error_code=e.code, error_message=e.message, duration_ms=0,
            boot_id=tctx.ctx.boot_id)
        raise
    inv_id = _record_invocation(
        tctx.db, request_id=request_id, spec=spec, principal=tctx.principal,
        confirmation_source=confirmation_source, args_hash=args_hash,
        args=args, outcome="succeeded", result=result, duration_ms=duration,
        boot_id=tctx.ctx.boot_id)
    return result, inv_id, duration


def _execute_batch(tctx: ToolContext, spec: ToolSpec, prepared: dict,
                   request_id: str | None,
                   confirmation_source: str | None) -> dict:
    results = []
    succeeded = failed = 0
    invocations = []
    for idx, item in enumerate(prepared["items"]):
        item_hash = _sha256(canonical_json(item))
        try:
            result, duration = _run_with_timeout(spec, tctx, item)
            result = _truncate_result(result, spec.max_output_chars)
            inv_id = _record_invocation(
                tctx.db, request_id=request_id, spec=spec,
                principal=tctx.principal,
                confirmation_source=confirmation_source, args_hash=item_hash,
                args=item, outcome="succeeded", result=result,
                duration_ms=duration, boot_id=tctx.ctx.boot_id)
            invocations.append(inv_id)
            succeeded += 1
            results.append({"index": idx, "ok": True, "invocation_id": inv_id,
                            "result": result})
        except ToolError as e:
            inv_id = _record_invocation(
                tctx.db, request_id=request_id, spec=spec,
                principal=tctx.principal,
                confirmation_source=confirmation_source, args_hash=item_hash,
                args=item,
                outcome="denied" if e.status_code in (401, 403) else "failed",
                error_code=e.code, error_message=e.message,
                boot_id=tctx.ctx.boot_id)
            invocations.append(inv_id)
            failed += 1
            results.append({"index": idx, "ok": False, "invocation_id": inv_id,
                            "error": {"code": e.code, "message": e.message,
                                      "details": e.details}})
    return {"status": "executed", "tool_name": spec.name,
            "request_id": request_id, "batch": True,
            "count": len(prepared["items"]), "succeeded": succeeded,
            "failed": failed, "partial": failed > 0,
            "confirmation_source": confirmation_source,
            "results": results, "invocations": invocations}


def _execute_batch_direct(tctx: ToolContext, spec: ToolSpec,
                          prepared: dict, request_id: str | None,
                          confirmation_source: str | None) -> dict:
    return _execute_batch(tctx, spec, prepared, request_id, confirmation_source)


# --------------------------------------------------------------- confirm

def _ticket_hash(request_id: str, tool_name: str, canonical_args_hash: str,
                 caller_id: str, executor_caller_id: str, boot_id: str,
                 token: str) -> str:
    material = "lht-v1|" + "|".join([
        str(request_id), str(tool_name), str(canonical_args_hash),
        str(caller_id), str(executor_caller_id), str(boot_id), str(token)])
    return _sha256(material)


def _raise_status_error(raw: dict) -> None:
    status = raw.get("status")
    if status == "pending_confirmation":
        raise ToolError("not_confirmed",
                        "request has not been confirmed yet", status_code=409,
                        details={"request_id": raw.get("request_id")})
    if status == "approved":
        raise ToolError("request_already_confirmed",
                        "request was already confirmed", status_code=409,
                        details={"request_id": raw.get("request_id")})
    if status == "executed":
        raise ToolError("request_already_used",
                        "execution ticket was already used", status_code=409,
                        details={"request_id": raw.get("request_id")})
    if status == "rejected":
        raise ToolError("request_rejected", "request was rejected by the human",
                        status_code=409,
                        details={"request_id": raw.get("request_id")})
    if status == "expired":
        raise ToolError("request_expired", "request has expired; preview again",
                        status_code=409,
                        details={"request_id": raw.get("request_id")})
    if status == "revoked":
        raise ToolError("request_revoked",
                        "request was revoked (service restart / boot mismatch)",
                        status_code=409,
                        details={"request_id": raw.get("request_id")})
    raise ToolError("request_conflict", f"request is in status {status!r}",
                    status_code=409,
                    details={"request_id": raw.get("request_id")})


def confirm_request(ctx, principal: dict, request_id: str, *,
                    decision: str = "approve", reason: str = "",
                    ui_session_token: str | None = None,
                    cli_tty_token: str | None = None) -> dict:
    _ensure_writable(ctx)
    principal = _check_principal(principal)
    if decision not in ("approve", "reject"):
        raise ToolError("invalid_decision",
                        "decision must be approve or reject", status_code=422)
    if not _has_scope(principal, "tools:confirm"):
        raise ToolError("insufficient_scope",
                        "credential lacks required scope: tools:confirm",
                        status_code=403,
                        details={"required": "tools:confirm"})
    raw = tooling_service.get_request_raw(ctx.db, request_id)
    if raw is None:
        raise ToolError("request_not_found",
                        f"tool request {request_id} not found", status_code=404)
    if str(raw.get("boot_id")) != str(ctx.boot_id):
        tooling_service.revoke_request_if_boot_mismatch(
            ctx.db, request_id, str(ctx.boot_id))
        raise ToolError("request_revoked",
                        "request belongs to an older service boot; preview again",
                        status_code=409, details={"request_id": request_id})
    if raw["status"] in ("pending_confirmation", "approved") and \
            _expired(raw["expires_at"]):
        raw = tooling_service.mark_expired(ctx.db, request_id) or raw
    if raw["status"] != "pending_confirmation":
        _raise_status_error(raw)

    mode = policy(ctx.cfg)["confirmation_mode"]
    credential_type = str(principal.get("credential_type") or "external_client")
    source: str
    proof_id: str | None = None
    executor_caller_id: str
    if mode in ("human", "always_preview"):
        if credential_type == "desktop_owner":
            if not ui_session_token:
                raise ToolError("ui_session_required",
                                "local-ui confirmation requires a desktop UI "
                                "session header X-LitHub-UI-Session",
                                status_code=403)
            ver = ctx.ui_sessions.verify(
                ui_session_token, client_id=principal["client_id"],
                credential_type="desktop_owner", boot_id=ctx.boot_id)
            if not ver.get("ok"):
                raise ToolError(
                    "ui_session_invalid",
                    f"UI session rejected ({ver.get('reason') or 'invalid'})",
                    status_code=403,
                    details={"reason": ver.get("reason")})
            source = "local-ui"
            proof_id = ver.get("session_id")
            executor_caller_id = str(principal["client_id"])
        elif credential_type == "cli_owner":
            if not cli_tty_token:
                raise ToolError("cli_tty_proof_required",
                                "cli-tty confirmation requires a real-TTY proof "
                                "header X-LitHub-CLI-TTY", status_code=403)
            ver = ctx.cli_tty.verify(
                cli_tty_token, client_id=principal["client_id"],
                request_id=request_id, boot_id=ctx.boot_id)
            if not ver.get("ok"):
                raise ToolError(
                    "cli_tty_invalid",
                    f"CLI TTY proof rejected ({ver.get('reason') or 'invalid'})",
                    status_code=403, details={"reason": ver.get("reason")})
            ctx.cli_tty.consume(cli_tty_token)
            source = "cli-tty"
            proof_id = ver.get("proof_id")
            executor_caller_id = str(principal["client_id"])
        else:
            raise ToolError(
                "confirmation_source_not_allowed",
                "external clients cannot confirm requests in "
                f"{mode!r} mode; only local-ui or cli-tty may confirm",
                status_code=403,
                details={"confirmation_mode": mode,
                         "credential_type": credential_type})
    elif mode == "headless":
        if not (_has_scope(principal, "tools:write")
                and _has_scope(principal, "tools:confirm")):
            raise ToolError(
                "insufficient_scope",
                "headless confirmation requires both tools:write and tools:confirm",
                status_code=403,
                details={"required": ["tools:write", "tools:confirm"],
                         "scopes": list(principal.get("scopes") or [])})
        if str(principal["client_id"]) != str(raw["caller_id"]):
            raise ToolError(
                "caller_mismatch",
                "headless mode requires the requesting client to confirm its own "
                "request (self-confirm)",
                status_code=403,
                details={"caller_id": raw["caller_id"]})
        source = "api-headless"
        executor_caller_id = str(principal["client_id"])
    else:
        raise ToolError("invalid_confirmation_mode",
                        f"unsupported confirmation mode {mode!r}",
                        status_code=500)

    if decision == "reject":
        updated = tooling_service.confirm_request(
            ctx.db, request_id, decision="reject",
            confirmation_source=source,
            confirmed_by=str(principal["client_id"]), boot_id=str(ctx.boot_id),
            proof_id=proof_id, reason=reason)
        if updated is None:
            fresh = tooling_service.get_request_raw(ctx.db, request_id)
            if fresh is None:
                raise ToolError("request_not_found", "request vanished",
                                status_code=404)
            if fresh["status"] != "pending_confirmation" and \
                    _expired(fresh.get("expires_at", "")) and \
                    fresh["status"] != "expired":
                fresh = tooling_service.mark_expired(ctx.db, request_id) or fresh
            _raise_status_error(fresh)
        return _request_response(updated)

    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token_hash = _ticket_hash(request_id, raw["tool_name"],
                              raw["canonical_args_hash"], raw["caller_id"],
                              executor_caller_id, str(ctx.boot_id), token)
    updated = tooling_service.confirm_request(
        ctx.db, request_id, decision="approve",
        confirmation_source=source,
        confirmed_by=str(principal["client_id"]),
        executor_caller_id=executor_caller_id,
        execution_token_hash=token_hash, proof_id=proof_id,
        boot_id=str(ctx.boot_id))
    if updated is None:
        fresh = tooling_service.get_request_raw(ctx.db, request_id)
        if fresh is None:
            raise ToolError("request_not_found", "request vanished",
                            status_code=404)
        _raise_status_error(fresh)
    resp = _request_response(updated)
    resp["execution_token"] = token
    resp["confirmation_source"] = source
    resp["executor_caller_id"] = executor_caller_id
    resp["next_step"] = "execute"
    return resp


# --------------------------------------------------------------- execute

def execute_request(ctx, principal: dict, request_id: str, *,
                    execution_token: str | None = None,
                    arguments: Any = None, batch: list | None = None) -> dict:
    _ensure_writable(ctx)
    principal = _check_principal(principal)
    raw = tooling_service.get_request_raw(ctx.db, request_id)
    if raw is None:
        raise ToolError("request_not_found",
                        f"tool request {request_id} not found", status_code=404)
    if str(raw.get("boot_id")) != str(ctx.boot_id):
        tooling_service.revoke_request_if_boot_mismatch(
            ctx.db, request_id, str(ctx.boot_id))
        raise ToolError("request_revoked",
                        "request belongs to an older service boot; preview again",
                        status_code=409, details={"request_id": request_id})
    if raw["status"] not in ("approved",):
        if raw["status"] in ("pending_confirmation", "approved") and \
                _expired(raw["expires_at"]):
            raw = tooling_service.mark_expired(ctx.db, request_id) or raw
        _raise_status_error(raw)
    if _expired(raw["expires_at"]):
        raw = tooling_service.mark_expired(ctx.db, request_id) or raw
        _raise_status_error(raw)
    if not execution_token or not isinstance(execution_token, str):
        raise ToolError("invalid_execution_token",
                        "execution_token is required", status_code=403)
    if str(principal["client_id"]) != str(raw.get("executor_caller_id")):
        raise ToolError(
            "caller_mismatch",
            "only the confirming caller may execute this request",
            status_code=403,
            details={"request_id": request_id})
    spec = get_spec(raw["tool_name"])
    if spec is None:
        raise ToolError("tool_not_found",
                        f"tool {raw['tool_name']!r} is no longer registered",
                        status_code=404)
    # execute scope: mutating -> tools:write; read-only -> tools:read or write
    if spec.read_only:
        if not (_has_scope(principal, "tools:read")
                or _has_scope(principal, "tools:write")):
            raise ToolError("insufficient_scope",
                            "credential lacks tools:read/tools:write",
                            status_code=403)
    else:
        if not _has_scope(principal, "tools:write"):
            raise ToolError("insufficient_scope",
                            "credential lacks required scope: tools:write",
                            status_code=403,
                            details={"required": "tools:write"})

    expected_hash = _ticket_hash(
        request_id, raw["tool_name"], raw["canonical_args_hash"],
        raw["caller_id"], str(raw.get("executor_caller_id")),
        str(raw.get("boot_id")), execution_token)
    stored_hash = str(raw.get("execution_token_hash") or "")
    if not stored_hash or not hmac.compare_digest(expected_hash, stored_hash):
        raise ToolError("invalid_execution_token",
                        "execution token does not match this request",
                        status_code=403)

    # parameter change check (arguments are optional; stored args used otherwise)
    if arguments is not None or batch is not None:
        prepared = prepare_payload(spec, arguments, batch, cfg=ctx.cfg,
                                   check_batch=True)
        if (prepared["canonical_hash"] != raw["canonical_args_hash"]
                or prepared["canonical_json"] != raw["canonical_args_json"]):
            raise ToolError(
                "arguments_changed",
                "arguments differ from the previewed request; preview again",
                status_code=409,
                details={"request_id": request_id,
                         "expected_hash": raw["canonical_args_hash"],
                         "received_hash": prepared["canonical_hash"]})
        prepared_use = prepared
    else:
        try:
            payload = json.loads(raw["canonical_args_json"])
        except Exception as e:
            raise ToolError("invalid_request",
                            f"stored canonical arguments are invalid: {e}",
                            status_code=500)
        if canonical_json(payload) != raw["canonical_args_json"] or \
                _sha256(raw["canonical_args_json"]) != raw["canonical_args_hash"]:
            raise ToolError("invalid_request",
                            "stored canonical arguments hash mismatch",
                            status_code=500)
        if isinstance(payload, dict) and "batch" in payload and \
                isinstance(payload["batch"], list):
            prepared_use = {"payload": payload, "canonical_json": raw["canonical_args_json"],
                            "canonical_hash": raw["canonical_args_hash"],
                            "is_batch": True, "items": payload["batch"],
                            "count": len(payload["batch"])}
        else:
            prepared_use = {"payload": payload,
                            "canonical_json": raw["canonical_args_json"],
                            "canonical_hash": raw["canonical_args_hash"],
                            "is_batch": False, "items": [], "count": 1}
    # live batch policy re-check before consuming the ticket (settings may
    # have been tightened after the preview was confirmed)
    if prepared_use["is_batch"]:
        pol = policy(ctx.cfg)
        if not pol["allow_batch_actions"]:
            raise ToolError("batch_disabled",
                            "batch actions are disabled by ai_tools.allow_batch_actions",
                            status_code=400)
        if prepared_use["count"] > pol["batch_max_items"]:
            raise ToolError("batch_too_large",
                            f"batch has {prepared_use['count']} items; "
                            f"maximum is {pol['batch_max_items']}",
                            status_code=400)

    consumed = tooling_service.consume_approved_request(
        ctx.db, request_id, executor_caller_id=str(principal["client_id"]),
        canonical_args_hash=raw["canonical_args_hash"],
        execution_token_hash=expected_hash, boot_id=str(ctx.boot_id))
    if not consumed:
        fresh = tooling_service.get_request_raw(ctx.db, request_id)
        if fresh is None:
            raise ToolError("request_not_found", "request vanished",
                            status_code=404)
        _raise_status_error(fresh)

    tctx = tool_context(ctx, principal, request_id=request_id)
    source = raw.get("confirmation_source")
    if prepared_use["is_batch"]:
        out = _execute_batch(tctx, spec, prepared_use, request_id, source)
    else:
        args = prepared_use["payload"]
        try:
            result, inv_id, duration = _execute_single(
                tctx, spec, args, request_id, source,
                raw["canonical_args_hash"])
        except ToolError:
            raise
        out = {"status": "executed", "tool_name": spec.name,
               "request_id": request_id, "batch": False,
               "invocation_id": inv_id, "duration_ms": duration,
               "confirmation_source": source,
               "result": _truncate_result(result, spec.max_output_chars)}
    out["executed_at"] = tooling_service.now_iso()
    return out


# ---------------------------------------------------------- query helpers

def list_tools() -> list[dict]:
    return [describe(s) for s in all_tools()]


def get_tool_schema(tool_name: str) -> dict:
    spec = get_spec(tool_name)
    if spec is None:
        raise ToolError("tool_not_found", f"unknown tool {tool_name!r}",
                        status_code=404)
    return describe(spec)


def get_request(ctx, request_id: str) -> dict:
    tooling_service.ensure_schema(ctx.db)
    raw = tooling_service.get_request_raw(ctx.db, request_id)
    if raw is None:
        raise ToolError("request_not_found",
                        f"tool request {request_id} not found", status_code=404)
    if raw["status"] in ("pending_confirmation", "approved") and \
            _expired(raw["expires_at"]):
        if not getattr(ctx, "read_only", False):
            raw = tooling_service.mark_expired(ctx.db, request_id) or raw
        else:
            raw["status"] = "expired"
    resp = _request_response(raw)
    if raw.get("status") == "executed":
        inv = tooling_service.list_invocations(ctx.db, request_id=request_id)
        resp["invocations"] = inv
    return resp


def list_requests(ctx, *, status: str | None = None,
                  caller_id: str | None = None, limit: int = 100) -> list[dict]:
    tooling_service.ensure_schema(ctx.db)
    rows = tooling_service.list_requests(ctx.db, status=status,
                                         caller_id=caller_id, limit=limit)
    return rows


def list_invocations(ctx, *, request_id: str | None = None,
                     tool_name: str | None = None,
                     limit: int = 100) -> list[dict]:
    tooling_service.ensure_schema(ctx.db)
    return tooling_service.list_invocations(ctx.db, request_id=request_id,
                                            tool_name=tool_name, limit=limit)


__all__ = [
    "policy", "prepare_payload", "preview_tool", "call_tool",
    "confirm_request", "execute_request", "list_tools", "get_tool_schema",
    "get_request", "list_requests", "list_invocations", "REQUEST_TTL_S",
]
