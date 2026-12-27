"""仅给集成下载器使用的请求会话。独立下载模块与进程全局代理保持不变。"""
from time import monotonic
from urllib.parse import urlsplit

import requests


def configure_scihub(dl, trust_env):
    # 首次测速失败也不能把明确指定或已检测成功的地址悄悄换回直连。
    if len(dl.proxy_manager.proxies) == 1:
        dl.current_proxy = dl.proxy_manager.proxies[0]
        dl._update_session_proxy()
    dl.session = DownloadSession(dl.session, trust_env)
    dl.session.require_proxy = dl.require_proxy


class DownloadSession(requests.Session):
    """优先使用下载器选中的代理。记录实际发送阶段，不记录代理凭证或请求路径。"""

    def __init__(self, original, trust_env):
        super().__init__()
        self.headers.update(original.headers)
        self.proxies.update(original.proxies)
        self.trust_env = trust_env is not False
        self.require_proxy = False
        self.begin(None)
        original.close()

    def begin(self, report, *, cancelled=None):
        self.cancelled = cancelled
        self.report = report
        self.attempts = self.network_errors = 0
        self.route = ""
        self.last_error = ""

    def connection_failure(self):
        if self.attempts and self.network_errors == self.attempts:
            return (f"Sci-Hub {self.attempts} 次请求均连接失败，"
                    f"最后一次 {self.route} · {self.last_error}")
        return ""

    def merge_environment_settings(self, url, proxies, stream, verify, cert):
        from ..proxy_env import startup_proxies
        # requests 的环境代理优先于 Session.proxies。将已选地址放到请求级，
        # 保留 trust_env 对 CA 证书及未指定代理时的正常作用。
        selected = dict(self.proxies)
        if not selected and self.trust_env:
            selected = startup_proxies(url)
        selected.update(proxies or {})
        return super().merge_environment_settings(url, selected, stream, verify, cert)

    def pdf_chunks(self, response):
        """Count actual decoded bytes. Never infer speed from Content-Length."""
        start = monotonic()
        last = start
        received = reported = 0
        for chunk in response.iter_content(chunk_size=65536):
            if self.cancelled and self.cancelled():
                return
            if not chunk:
                continue
            yield chunk
            received += len(chunk)
            now = monotonic()
            if not reported or now - last >= 0.5:
                self._progress(received, now - start)
                reported, last = received, now
            if self.cancelled and self.cancelled():
                return
        if received > reported:
            self._progress(received, monotonic() - start)

    def _progress(self, received, elapsed):
        if self.report:
            text = f"Sci-Hub · 正在传输 PDF · 已接收 {received} 字节"
            if elapsed >= 0.1:
                text += f" · 平均 {received / elapsed / 1024:.2f} KiB/s"
            self.report(text)

    def send(self, request, **kwargs):
        if self.cancelled and self.cancelled():
            raise requests.RequestException("批次已停止")
        proxy = requests.utils.select_proxy(request.url, kwargs.get("proxies") or {})
        self.route = "代理" if proxy else "直连"
        try:
            if self.require_proxy and not proxy:
                self.route = "未选到代理，已阻止直连"
                raise requests.exceptions.ProxyError(self.route)
            if self.report:
                timeout = kwargs.get("timeout")
                if isinstance(timeout, tuple) and len(timeout) == 2 and all(isinstance(t, (int, float)) for t in timeout):
                    limit = f" · 连接超时 {timeout[0]:g} 秒 / 读取超时 {timeout[1]:g} 秒"
                elif isinstance(timeout, (float, int)):
                    limit = f" · 超时 {timeout} 秒"
                else:
                    limit = ""
                phase = "获取 PDF" if kwargs.get("stream") else "请求镜像页面"
                self.report(f"Sci-Hub 请求 {self.attempts + 1} · {urlsplit(request.url).hostname} · "
                            f"{self.route} · {phase}{limit}")
            if self.cancelled and self.cancelled():
                raise requests.RequestException("批次已停止")
            self.attempts += 1
            return super().send(request, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            self.network_errors += 1
            self.last_error = type(exc).__name__
            if "NameResolutionError" in str(exc):
                self.last_error = "域名解析失败"
            raise
