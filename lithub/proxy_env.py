"""启动时清理全局代理，只为允许读取环境代理的下载会话保留进程内副本。"""
import os

_saved = {}


def capture():
    global _saved
    _saved = {key: os.environ.get(key + "_proxy") or os.environ.get(key.upper() + "_PROXY")
              for key in ("http", "https", "all")}


def startup_proxies(url):
    from requests.utils import should_bypass_proxies
    if not any(_saved.values()) or should_bypass_proxies(url, no_proxy=None):
        return {}
    return {key: _saved.get(key) or _saved["all"] for key in ("http", "https")
            if _saved.get(key) or _saved["all"]}
