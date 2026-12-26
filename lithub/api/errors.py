"""Unified API error envelope: ``{"error": {"code", "message", "details"}}``."""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..asset_store import AssetStoreError
from ..auth.clients import ClientError
from ..core.bootstrap import BootstrapError
from ..core.lock import LeaseError, LeaseMismatch, LockError, WriteLeaseRequired
from ..db import DatabaseNotFoundError, LegacyFilesReadOnlyError, ReadOnlyViolation
from ..services.tasks import TaskError
from ..ai_tools.errors import ToolError

logger = logging.getLogger("lithub.errors")

STATUS_CODES = {
    400: "bad_request",
    401: "auth_required",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "too_many_requests",
    500: "internal_error",
    501: "not_configured",
    502: "bad_gateway",
    503: "service_unavailable",
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def error_body(code: str, message: Any, details: Any = None) -> dict:
    return {"error": {"code": code, "message": _text(message),
                      "details": details}}


def error_response(status_code: int, code: str | None = None,
                   message: Any = "", details: Any = None,
                   headers: dict[str, str] | None = None) -> JSONResponse:
    status = int(status_code)
    if not 400 <= status <= 599:
        status = 400
    code = code or STATUS_CODES.get(status, "error")
    return JSONResponse(status_code=status,
                        content=error_body(code, message, details),
                        headers=headers)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        status = int(exc.status_code or 500)
        code = STATUS_CODES.get(status, "error")
        headers = dict(getattr(exc, "headers", None) or {})
        detail = exc.detail
        if status == 401 and "WWW-Authenticate" not in headers:
            headers["WWW-Authenticate"] = "Bearer"
        if status == 400 and isinstance(detail, str) and detail.lower().startswith("not configured"):
            code = "not_configured"
        return error_response(status, code, _text(detail), headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(request: Request, exc: RequestValidationError):
        details = []
        for err in exc.errors()[:50]:
            details.append({
                "loc": [str(x) for x in (err.get("loc") or [])],
                "msg": _text(err.get("msg")),
                "type": _text(err.get("type")),
            })
        return error_response(422, "validation_error", "请求参数校验失败", details)

    @app.exception_handler(AssetStoreError)
    async def _asset_exc(request: Request, exc: AssetStoreError):
        status = int(getattr(exc, "status_code", 400) or 400)
        if not 400 <= status <= 599:
            status = 400
        code = str(getattr(exc, "code", None) or "asset_store_error")
        msg = (f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
        return error_response(status, code, msg)

    @app.exception_handler(ClientError)
    async def _client_exc(request: Request, exc: ClientError):
        return error_response(int(exc.status_code or 422), exc.code, str(exc))

    @app.exception_handler(LegacyFilesReadOnlyError)
    async def _legacy_files_exc(request: Request, exc: LegacyFilesReadOnlyError):
        return error_response(
            409, "LEGACY_FILES_READ_ONLY",
            "旧 files 视图是只读兼容层，写入请使用 AssetStore/资产接口")

    @app.exception_handler(ReadOnlyViolation)
    async def _readonly_exc(request: Request, exc: ReadOnlyViolation):
        return error_response(409, "READ_ONLY_VIOLATION", str(exc))

    @app.exception_handler(DatabaseNotFoundError)
    async def _db_missing_exc(request: Request, exc: DatabaseNotFoundError):
        return error_response(404, "DB_NOT_FOUND", str(exc))

    @app.exception_handler(WriteLeaseRequired)
    async def _lease_required_exc(request: Request, exc: WriteLeaseRequired):
        return error_response(409, "WRITE_LEASE_REQUIRED", str(exc))

    @app.exception_handler(LeaseMismatch)
    async def _lease_mismatch_exc(request: Request, exc: LeaseMismatch):
        return error_response(409, "WRITE_LEASE_MISMATCH", str(exc))

    @app.exception_handler(LeaseError)
    async def _lease_exc(request: Request, exc: LeaseError):
        return error_response(409, "WRITE_LEASE_INVALID", str(exc))

    @app.exception_handler(BootstrapError)
    async def _bootstrap_exc(request: Request, exc: BootstrapError):
        details = exc.details
        if isinstance(details, dict) and "owner_status" in details:
            details = {"owner_status": {
                k: v for k, v in (details.get("owner_status") or {}).items()
                if k in ("ok", "status", "path")}}
        return error_response(int(exc.status_code or 500), exc.code, str(exc),
                              details)

    @app.exception_handler(TaskError)
    async def _task_exc(request: Request, exc: TaskError):
        return error_response(int(exc.status_code or 400), exc.code,
                              str(exc), exc.details)

    @app.exception_handler(ToolError)
    async def _tool_exc(request: Request, exc: ToolError):
        return error_response(int(exc.status_code or 400), exc.code,
                              exc.message or str(exc), exc.details)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return error_response(500, "internal_error", "内部服务器错误")
