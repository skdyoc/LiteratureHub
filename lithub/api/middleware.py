"""API guard middleware: Bearer auth + scopes for /api and /api/v1, plus
Deprecation/Sunset headers and call logging for the legacy /api prefix.

Rules (2.0-b1):
* every /api/v1 and legacy /api request requires ``Authorization: Bearer``
  except the public ``GET /api/v1/health`` and ``GET /api/v1/version``;
* scope: GET/HEAD/OPTIONS need ``read`` (client-management endpoints need
  ``admin``); all other methods need ``admin``; missing scope -> 403
  ``insufficient_scope``;
* ``credential_type`` comes only from the server-side api_clients row
  (never from request bodies/headers);
* legacy /api responses carry ``Deprecation`` + ``Sunset`` + ``Link`` and a
  log line (method, path without query string, status, client_id) - never
  the Authorization header or token.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote

from ..auth import clients as clients_mod
from ..auth import scopes as scopes_mod
from ..core.bootstrap import current_context
from .errors import error_response

logger = logging.getLogger("lithub.api.legacy")

#: RFC 9745 Deprecation (Unix seconds) / RFC 8594 Sunset (HTTP-date)
LEGACY_DEPRECATION = "@1796083200"
LEGACY_SUNSET = "Wed, 30 Jun 2027 23:59:59 GMT"

PUBLIC_V1_PATHS = frozenset({"/api/v1/health", "/api/v1/version"})

_BEARER_RE = re.compile(r"^Bearer\s+(\S+)\s*$", re.IGNORECASE)


def is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def is_v1_path(path: str) -> bool:
    return path == "/api/v1" or path.startswith("/api/v1/")


def is_legacy_path(path: str) -> bool:
    return is_api_path(path) and not is_v1_path(path)


def is_public_path(path: str, method: str = "GET") -> bool:
    clean = path[:-1] if path.endswith("/") and path != "/" else path
    return (method or "GET").upper() == "GET" and clean in PUBLIC_V1_PATHS


def _is_clients_path(path: str) -> bool:
    clean = path.rstrip("/") or "/"
    return (clean == "/api/v1/clients" or clean.startswith("/api/v1/clients/")
            or clean == "/api/clients" or clean.startswith("/api/clients/"))


def _rest_of_api(path: str) -> str:
    clean = path.rstrip("/") or "/"
    if clean.startswith("/api/v1"):
        return clean[len("/api/v1"):] or "/"
    if clean.startswith("/api"):
        return clean[len("/api"):] or "/"
    return clean


def _is_tools_path(path: str) -> bool:
    rest = _rest_of_api(path)
    return rest == "/tools" or rest.startswith("/tools/")


def _tools_scope_alternatives(method: str, path: str) -> tuple[str, ...] | None:
    """Dedicated tools:* scopes for /tools* (both /api/v1 and /api)."""
    if not _is_tools_path(path):
        return None
    m = (method or "GET").upper()
    rest = _rest_of_api(path)
    segs = [s for s in rest.split("/") if s]      # ["tools", ...]
    if m in ("GET", "HEAD", "OPTIONS"):
        return (scopes_mod.TOOLS_READ,)
    if len(segs) >= 3 and segs[1] == "requests" and segs[3:4] == ["confirm"]:
        # /tools/requests/{id}/confirm  (also .../reject)
        return (scopes_mod.TOOLS_CONFIRM,)
    if len(segs) >= 3 and segs[1] == "requests" and segs[3:4] == ["reject"]:
        return (scopes_mod.TOOLS_CONFIRM,)
    if len(segs) >= 4 and segs[1] == "requests" and segs[3] == "execute":
        # handler enforces the exact per-tool scope (read vs write)
        return (scopes_mod.TOOLS_READ, scopes_mod.TOOLS_WRITE)
    if len(segs) == 3 and segs[2] in ("call", "preview"):
        # handler enforces tools:read for read-only tools / tools:write for
        # mutating tools; middleware accepts either authenticated tools scope
        return (scopes_mod.TOOLS_READ, scopes_mod.TOOLS_WRITE)
    return (scopes_mod.TOOLS_READ,)


def required_scopes(method: str, path: str) -> tuple[str, ...]:
    tool_scopes = _tools_scope_alternatives(method, path)
    if tool_scopes is not None:
        return tool_scopes
    return (required_scope(method, path),)


def required_scope(method: str, path: str) -> str:
    m = (method or "GET").upper()
    if m in ("GET", "HEAD", "OPTIONS"):
        # client management is administrative even when read via GET; match
        # path segments/prefixes only (not arbitrary substrings such as an
        # image filename like papers/1/images/clients.jpg)
        if _is_clients_path(path):
            return scopes_mod.ADMIN
        return scopes_mod.READ
    return scopes_mod.ADMIN


def _header(scope: dict, name: bytes) -> str | None:
    for k, v in scope.get("headers") or ():
        if k.lower() == name:
            try:
                return v.decode("latin-1")
            except Exception:
                return None
    return None


def _legacy_headers(path: str) -> dict[str, str]:
    rest = path[len("/api"):] if path.startswith("/api") else ""
    # header values must be latin-1: percent-encode non-ASCII path segments
    rest = quote(rest, safe="/:@!$&'()*+,;=")
    successor = "/api/v1" + (rest if rest.startswith("/") else "")
    return {
        "Deprecation": LEGACY_DEPRECATION,
        "Sunset": LEGACY_SUNSET,
        "Link": f'<{successor}>; rel="successor-version"',
    }


class ApiGuardMiddleware:
    """Pure ASGI middleware (no body consumption; multipart/FileResponse safe)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope: dict, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if not is_api_path(path):
            await self.app(scope, receive, send)
            return
        method = scope.get("method") or "GET"
        legacy = is_legacy_path(path)
        legacy_hdrs = _legacy_headers(path) if legacy else {}
        state = scope.setdefault("state", {})
        state.setdefault("principal", None)
        status: dict[str, int | None] = {"code": None}
        client_id = "-"

        async def _send(message: dict) -> None:
            if message.get("type") == "http.response.start":
                status["code"] = message.get("status")
                if legacy_hdrs:
                    headers = list(message.get("headers") or [])
                    existing = {k.lower() for k, _ in headers}
                    for k, v in legacy_hdrs.items():
                        kb = k.lower().encode("latin-1")
                        if kb not in existing:
                            headers.append((kb, v.encode("latin-1", "replace")))
                    message = {**message, "headers": headers}
            await send(message)

        def _finish_log() -> None:
            if legacy:
                try:
                    logger.info("legacy_api method=%s path=%s status=%s client_id=%s",
                                method, path, status["code"] if status["code"] is not None else "-",
                                client_id)
                except Exception:
                    pass

        async def _reject(resp) -> None:
            await resp(scope, receive, _send)
            _finish_log()

        if not is_public_path(path, method):
            auth = _header(scope, b"authorization")
            m = _BEARER_RE.match(auth or "")
            if not m:
                await _reject(error_response(
                    401, "auth_required",
                    "需要 Bearer token（Authorization: Bearer <token>）",
                    headers={"WWW-Authenticate": "Bearer"}))
                return
            token = m.group(1)
            ctx = current_context()
            if ctx is None or ctx.db is None:
                await _reject(error_response(
                    503, "service_unavailable", "服务尚未初始化完成，请稍后重试"))
                return
            try:
                principal = clients_mod.authenticate(ctx.db, token)
            except Exception:
                principal = None
            if not principal:
                await _reject(error_response(
                    401, "invalid_token", "Bearer token 无效或已吊销",
                    headers={"WWW-Authenticate": "Bearer"}))
                return
            allowed = required_scopes(method, path)
            if not any(scopes_mod.has_scope(principal, s) for s in allowed):
                await _reject(error_response(
                    403, "insufficient_scope",
                    f"该凭据缺少所需权限: {' 或 '.join(allowed)}"))
                return
            client_id = principal["client_id"]
            state["principal"] = principal
            state["ctx"] = ctx
            if not ctx.read_only:
                clients_mod.touch_last_used(ctx.db, client_id)

        try:
            await self.app(scope, receive, _send)
        except Exception:
            # Starlette's ServerErrorMiddleware sits OUTSIDE user middleware:
            # if an unhandled exception escapes the route it would generate
            # the 500 response without passing our legacy headers / logging.
            # Catch it here (only when no response was started yet), log it
            # (redaction is installed globally), and send the unified envelope
            # through _send so legacy /api responses still carry
            # Deprecation/Sunset/Link.
            if status["code"] is not None:
                raise
            try:
                logging.getLogger("lithub.errors").exception(
                    "unhandled error on %s %s", method, path)
            except Exception:
                pass
            resp = error_response(500, "internal_error", "内部服务器错误")
            await resp(scope, receive, _send)
        finally:
            _finish_log()
