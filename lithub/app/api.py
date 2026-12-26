"""app 窗口 ↔ 后端的 HTTP 客户端。

后端统一错误体是 ``{"error":{"code","message","details"}}``;出错时抛 ``ApiError``(状态码 +
错误文案 + code/details),``friendly_error`` 把它翻成可操作的话。两条纪律:

- **不读环境代理**(``trust_env=False``):这是 127.0.0.1 的本地服务,-shell 里的
  ``HTTPS_PROXY=127.0.0.1:7890`` 会把它也带进代理;
- 传输层可替换:测试注入 ``httpx.ASGITransport``,不开端口、不联网;
- Bearer token 只发给本地 base host,绝不发给外部绝对 URL。
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import paths


class ApiError(Exception):
    """后端拒绝(带状态码)或网络不可达(不带)。``status is None`` = 连不上。"""

    def __init__(self, message: Any, status: int | None = None,
                 code: str | None = None, details: Any = None):
        text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
        super().__init__(text)
        self.message = text
        self.status = status
        self.code = code
        self.details = details


def friendly_error(e: Exception, context: str) -> str:
    """Distinguish: network unreachable (no status) / 422 param error / 501 not
    configured / other server errors. Used for actionable toasts."""
    status = getattr(e, "status", None)
    if status is None:
        return context + ":网络不可达——无法连接本地服务,请确认服务已启动(start.bat)且端口正确"
    if status == 422:
        return context + ":参数错误(422),请检查输入内容的格式"
    if status == 501:
        return context + "(未配置):" + str(e)
    return f"{context} ({status}): {e}"


def _error_info(r: httpx.Response) -> tuple[Any, str | None, Any]:
    """(message, code, details) from the unified envelope (legacy `detail` fallback)."""
    try:
        body = r.json()
    except ValueError:
        return (r.text or r.reason_phrase), None, None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return (err.get("message") if err.get("message") not in (None, "") else
                    err.get("code") or body), err.get("code"), err.get("details")
        if "detail" in body:
            return body["detail"], None, None
    return body, None, None


def _clean(params: dict | None) -> dict | None:
    """A parameter that is None or "" is simply not sent."""
    if not params:
        return None
    out = {k: v for k, v in params.items() if v is not None and v != ""}
    return out or None


def _same_origin(base: str, path_or_url: str) -> bool:
    """True only for requests to our own base origin (never leak Bearer tokens)."""
    p = urlsplit(path_or_url)
    if not p.scheme and not p.netloc:
        return True
    b = urlsplit(base)
    return (p.scheme.lower(), p.netloc.lower()) == (b.scheme.lower(), b.netloc.lower())


class Client:
    """Every call blocks until the backend answers: use it from a worker thread
    (MainWindow.run), never from a paint handler."""

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None,
                 token: str | None = None):
        self.base = base_url.rstrip("/")
        self.token = token or None
        self._ui_session_token: str | None = None
        # connect: fail fast when the service is down; read: no limit - importing a
        # folder or a MinerU conversion can legitimately take minutes, as in the page
        self._c = httpx.Client(
            base_url=self.base, trust_env=False, transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=None))

    def close(self) -> None:
        self._ui_session_token = None
        self._c.close()

    # ---- building blocks -------------------------------------------------
    #: `timeout` is the HTTP timeout in every helper below - never a query parameter (it
    #: used to vanish into `**params` and ride along as `?timeout=4.0`: 2026-12-08, seen in the
    #: real service's log after closing the window)
    def request(self, method: str, path: str, *, params: dict | None = None,
                body: Any = None, content: bytes | None = None,
                files: list | None = None, timeout: float | None = None,
                extra_headers: dict[str, str] | None = None) -> httpx.Response:
        headers = None
        if _same_origin(self.base, path):
            headers = {}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            if extra_headers:
                headers.update(extra_headers)
            if not headers:
                headers = None
        try:
            r = self._c.request(method, path, params=_clean(params), json=body,
                                content=content, files=files, timeout=timeout,
                                headers=headers)
        except httpx.HTTPError as e:
            raise ApiError(f"{type(e).__name__}: {e}", None) from e
        if r.status_code >= 400:
            msg, code, details = _error_info(r)
            raise ApiError(msg, r.status_code, code=code, details=details)
        return r

    def get(self, path: str, timeout: float | None = None, **params) -> Any:
        return self.request("GET", path, params=params, timeout=timeout).json()

    def post(self, path: str, body: Any = None, timeout: float | None = None, **params) -> Any:
        return self.request("POST", path, params=params, body=body, timeout=timeout).json()

    def patch(self, path: str, body: Any = None, timeout: float | None = None, **params) -> Any:
        return self.request("PATCH", path, params=params, body=body, timeout=timeout).json()

    def delete(self, path: str, timeout: float | None = None, **params) -> Any:
        return self.request("DELETE", path, params=params, timeout=timeout).json()

    def get_bytes(self, path_or_url: str, timeout: float | None = None) -> bytes:
        """Binary answer (a PDF, an image). Accepts a path or an absolute URL
        (Markdown HTML carries absolute image addresses once the base is applied)."""
        r = self.request("GET", path_or_url, timeout=timeout)
        return r.content

    def upload(self, path: str, files: list[tuple[str, bytes]], timeout: float | None = None,
               **params) -> Any:
        """Multipart upload: `files` = [(file name, bytes), ...] under the field `files`."""
        return self.request("POST", path, params=params, timeout=timeout,
                            files=[("files", (name, data, "application/pdf"))
                                   for name, data in files]).json()

    # ---- a few typed helpers the window shares ---------------------------
    def setting(self, key: str) -> Any:
        """One switch's current value straight from the service (no caching here)."""
        for g in self.get(paths.SETTINGS).get("groups") or []:
            for s in g.get("switches") or []:
                if s.get("key") == key:
                    return s.get("value")
        return None

    # ---- 2.0-b2: desktop UI session + AI tool confirmation (lazy) --------
    def ui_session(self, *, refresh: bool = False) -> str:
        """Lazy owner UI session handshake (never called by ordinary requests).

        The session token stays in memory only and is sent solely to the local
        base origin (same-origin guard applies to every extra header).
        """
        if self._ui_session_token and not refresh:
            return self._ui_session_token
        if not self.token or not _same_origin(self.base, "/api/v1/auth/ui-sessions"):
            raise ApiError("UI 会话需要本地服务与 owner 凭据", 401,
                           code="ui_session_required")
        data = self.post("/api/v1/auth/ui-sessions")
        token = (data or {}).get("token") if isinstance(data, dict) else None
        if not token:
            raise ApiError("服务未返回 UI 会话令牌", 500, code="ui_session_invalid")
        self._ui_session_token = str(token)
        return self._ui_session_token

    def confirm_tool_request(self, request_id: str, decision: str = "approve",
                             reason: str = "") -> dict:
        from urllib.parse import quote as _quote
        path = ("/api/v1/tools/requests/"
                + _quote(str(request_id), safe="") + "/confirm")
        body = {"decision": decision, "reason": reason or ""}
        tok = self.ui_session()
        try:
            r = self.request("POST", path, body=body,
                             extra_headers={"X-LitHub-UI-Session": tok})
        except ApiError as e:
            if e.status == 403 and e.code in ("ui_session_required",
                                               "ui_session_invalid"):
                tok = self.ui_session(refresh=True)
                r = self.request("POST", path, body=body,
                                 extra_headers={"X-LitHub-UI-Session": tok})
            else:
                raise
        return r.json()

    def execute_tool_request(self, request_id: str, execution_token: str,
                             *, arguments: Any = None) -> dict:
        from urllib.parse import quote as _quote
        path = ("/api/v1/tools/requests/"
                + _quote(str(request_id), safe="") + "/execute")
        body: dict[str, Any] = {"execution_token": execution_token}
        if arguments is not None:
            body["arguments"] = arguments
        return self.request("POST", path, body=body).json()

    def confirm_and_execute_tool(self, request_id: str, *,
                                 decision: str = "approve", reason: str = "",
                                 arguments: Any = None) -> dict:
        conf = self.confirm_tool_request(request_id, decision=decision,
                                         reason=reason)
        if decision != "approve":
            return conf
        token = (conf or {}).get("execution_token")
        if not token:
            raise ApiError("确认响应缺少一次性执行票据", 500,
                           code="invalid_execution_token")
        executed = self.execute_tool_request(request_id, str(token),
                                             arguments=arguments)
        conf_public = {k: v for k, v in dict(conf).items()
                       if k != "execution_token"}
        return {**executed, "confirmation": conf_public}
