"""app 窗口 ↔ 后端的 HTTP 客户端。

与页面的 ``api()`` / ``fetch`` 行为一致:出错时抛 ``ApiError``(状态码 + 后端的 detail 文案),
``friendly_error`` 把它翻成页面上那句可操作的话。两条纪律:

- **不读环境代理**(``trust_env=False``):这是 127.0.0.1 的本地服务,-shell 里的
  ``HTTPS_PROXY=127.0.0.1:7890`` 会把它也带进代理;
- 传输层可替换:测试注入 ``httpx.ASGITransport``,不开端口、不联网。
"""
from __future__ import annotations

import json
from typing import Any

import httpx

from . import paths


class ApiError(Exception):
    """后端拒绝(带状态码)或网络不可达(不带)。``status is None`` = 连不上。"""

    def __init__(self, message: Any, status: int | None = None):
        text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
        super().__init__(text)
        self.message = text
        self.status = status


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


def _detail(r: httpx.Response) -> Any:
    """The error text the way the page shows it: `detail` when there is one."""
    try:
        body = r.json()
    except ValueError:
        return r.text or r.reason_phrase
    if isinstance(body, dict) and "detail" in body:
        return body["detail"]
    return body


def _clean(params: dict | None) -> dict | None:
    """A parameter that is None or "" is simply not sent - like the page's URLSearchParams."""
    if not params:
        return None
    out = {k: v for k, v in params.items() if v is not None and v != ""}
    return out or None


class Client:
    """Every call blocks until the backend answers: use it from a worker thread
    (MainWindow.run), never from a paint handler."""

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.base = base_url.rstrip("/")
        # connect: fail fast when the service is down; read: no limit - importing a
        # folder or a MinerU conversion can legitimately take minutes, as in the page
        self._c = httpx.Client(
            base_url=self.base, trust_env=False, transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=None))

    def close(self) -> None:
        self._c.close()

    # ---- building blocks -------------------------------------------------
    #: `timeout` is the HTTP timeout in every helper below - never a query parameter (it
    #: used to vanish into `**params` and ride along as `?timeout=4.0`: 2026-12-08, seen in the
    #: real service's log after closing the window)
    def request(self, method: str, path: str, *, params: dict | None = None,
                body: Any = None, content: bytes | None = None,
                files: list | None = None, timeout: float | None = None) -> httpx.Response:
        try:
            r = self._c.request(method, path, params=_clean(params), json=body,
                                content=content, files=files, timeout=timeout)
        except httpx.HTTPError as e:
            raise ApiError(f"{type(e).__name__}: {e}", None) from e
        if r.status_code >= 400:
            raise ApiError(_detail(r), r.status_code)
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
    def version(self) -> str:
        """The interface build stamp; CDP batches refuse to wait on a stale client."""
        return str(self.get(paths.VERSION).get("ui_build") or "")

    def setting(self, key: str) -> Any:
        """One switch's current value straight from the service (no caching here)."""
        for g in self.get(paths.SETTINGS).get("groups") or []:
            for s in g.get("switches") or []:
                if s.get("key") == key:
                    return s.get("value")
        return None
