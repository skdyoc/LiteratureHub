"""仅给集成下载器使用的请求会话。独立下载模块与进程全局代理保持不变。"""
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

    def begin(self, report):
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

    def send(self, request, **kwargs):
        self.attempts += 1
        proxy = requests.utils.select_proxy(request.url, kwargs.get("proxies") or {})
        self.route = "直连"
        if proxy:
            parsed = urlsplit(proxy if "://" in proxy else "//" + proxy)
            self.route = f"代理 {parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
        try:
            if self.require_proxy and not proxy:
                self.route = "未选到代理，已阻止直连"
                raise requests.exceptions.ProxyError(self.route)
            if self.report:
                timeout = kwargs.get("timeout")
                if isinstance(timeout, tuple) and len(timeout) == 2:
                    limit = f" · 连接 {timeout[0]} 秒 / 读取 {timeout[1]} 秒"
                elif isinstance(timeout, (float, int)):
                    limit = f" · 超时 {timeout} 秒"
                else:
                    limit = ""
                phase = "读取 PDF" if kwargs.get("stream") else "查询 DOI"
                self.report(f"Sci-Hub 请求 {self.attempts} · {urlsplit(request.url).hostname} · "
                            f"{self.route} · {phase}{limit}")
            return super().send(request, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            self.network_errors += 1
            self.last_error = type(exc).__name__
            if "NameResolutionError" in str(exc):
                self.last_error = "域名解析失败"
            raise
