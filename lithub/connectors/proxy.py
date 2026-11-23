# -*- coding: utf-8 -*-
"""本机代理的按需启停(所有权原则:谁启动,谁关闭)。

背景(实测 2026-09-01 / 2026-09-17):LiteratureHub 的 CDP 下载在访问
IOP(10.1088)等站点时必须走本机 HTTP 代理,否则会停在 Radware 人机验证页
(`validate.perfdrive.com`)并最终报 unsupported_publisher。

纪律(来自 skill mihomo-vpn):
  1. 开启必测节点——端口在监听不等于节点可用;
  2. 任务完成必须关闭——但**只关本项目自己拉起来的那个**。

配置(config.local.json,全部可选):
    "connectors": {"cdp": {
        "proxy": "http://127.0.0.1:7890",
        "proxy_autostart": {
            "exe":  "…\\clash-win64.exe",
            "args": ["-d", "…\\.config\\clash", "-f", "…\\config.yaml"],
            "port": 7890,
            "health_url": "https://iopscience.iop.org",
            "start_timeout": 25
        }
    }}

未配置 proxy_autostart 时,只做探测:代理没开就如实返回 ready=False,
由调用方决定是否继续(下载会照常尝试,失败原因保持可见)。
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

# Windows: 不让代理内核弹控制台窗口
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


@dataclass
class ProxyHandle:
    url: str | None = None
    started_by_us: bool = False
    proc: subprocess.Popen | None = None
    ready: bool = False
    note: str = ""
    port: int | None = None

    def describe(self) -> str:
        if self.url is None:
            return "未配置代理"
        who = "项目启动" if self.started_by_us else "复用已有"
        state = "已就绪" if self.ready else "不可用"
        return f"{self.url} [{who}/{state}]{' - ' + self.note if self.note else ''}"


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _health_ok(proxy_url: str, probe_url: str, timeout: float = 12.0) -> bool:
    """端口开着不等于节点可用——实测纪律要求每次启用都真测一次。"""
    try:
        import requests
        r = requests.get(probe_url, timeout=timeout, allow_redirects=False,
                         proxies={"http": proxy_url, "https": proxy_url})
        return r.status_code < 500
    except Exception:
        return False


def _log(report, msg: str) -> None:
    if report:
        try:
            report(msg)
        except Exception:
            pass


def ensure_proxy(cfg, report=None) -> ProxyHandle:
    """确保 CDP 下载所需的代理可用。

    - 未配置 proxy          -> 返回 url=None 的句柄(调用方按直连处理);
    - 端口已在监听          -> 直接复用,**绝不动它**(可能是用户自己的代理);
    - 未监听且配了 autostart -> 启动内核,等端口就绪 + 健康检查。
    """
    url = (cfg.get("connectors.cdp.proxy") or "").strip()
    if not url:
        return ProxyHandle(url=None, ready=True)

    auto = cfg.get("connectors.cdp.proxy_autostart") or {}
    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = int(auto.get("port") or parsed.port or 7890)
    health_url = auto.get("health_url") or ""

    if _port_open(host, port):
        ok = _health_ok(url, health_url) if health_url else True
        note = "" if ok else "端口在监听但节点探测失败"
        if not ok:
            _log(report, f"代理 {url} 端口在监听,但节点不可用")
        return ProxyHandle(url=url, started_by_us=False, ready=ok,
                           note=note, port=port)

    exe = (auto.get("exe") or "").strip()
    if not exe:
        _log(report, f"代理 {url} 未运行,且未配置 proxy_autostart")
        return ProxyHandle(url=url, ready=False, port=port,
                           note="代理未运行且未配置 autostart")
    if not Path(exe).exists():
        return ProxyHandle(url=url, ready=False, port=port,
                           note=f"autostart exe 不存在: {exe}")

    args = [exe] + [str(a) for a in (auto.get("args") or [])]
    _log(report, "启动本机代理…")
    try:
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=_CREATE_NO_WINDOW)
    except Exception as e:
        return ProxyHandle(url=url, ready=False, port=port,
                           note=f"启动失败: {type(e).__name__}: {e}")

    timeout = float(auto.get("start_timeout") or 25)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:          # 内核自己退了
            return ProxyHandle(url=url, started_by_us=True, proc=proc,
                               ready=False, port=port,
                               note=f"内核启动即退出 (exit={proc.returncode})")
        if _port_open(host, port):
            break
        time.sleep(1)
    else:
        return ProxyHandle(url=url, started_by_us=True, proc=proc,
                           ready=False, port=port,
                           note=f"{timeout:.0f}s 内端口未就绪")

    ok = _health_ok(url, health_url) if health_url else True
    _log(report, f"代理已就绪 {url}" if ok else f"代理端口就绪但节点不通 {url}")
    return ProxyHandle(url=url, started_by_us=True, proc=proc, ready=ok,
                       port=port, note="" if ok else "节点健康检查未通过")


def release_proxy(handle: ProxyHandle | None, report=None) -> None:
    """只关闭本项目启动的代理;复用用户自己的进程时什么都不做。"""
    if handle is None or not handle.started_by_us or handle.proc is None:
        return
    try:
        handle.proc.terminate()
        try:
            handle.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            handle.proc.kill()
        _log(report, "已关闭本机代理(项目启动)")
    except Exception:
        pass


# ---- PAC:只有名单里的出版商走代理,其余一律直连(2026-09-20) ----------------
#
# 极性说明(user 明确 2026-09-20):**绝大多数出版商必须直连**——机构订阅多半
# 按 IP 给,走代理(Clash 出国)反而丢掉权限,实测同一篇 ASME:走代理是
# abstract 页、0 个 PDF 链接;直连是全文页、article-pdfLink=1。
# 只有极个别出版商(IOP 等)必须走代理。Chrome 单个 --proxy-server 无法表达
# "只让这些域名走代理",所以用 PAC。
#
# 注意:PAC 必须经 HTTP 提供 —— Chrome 153 实测**忽略 file:// 的 PAC**
# (把它指向死端口仍能正常打开页面)。

def pac_text(cfg) -> str:
    """生成 PAC:proxy_domains 里的域名走代理,其余 DIRECT。"""
    proxy = (cfg.get("connectors.cdp.proxy") or "").strip()
    domains = [str(d).strip().lower()
               for d in (cfg.get("connectors.cdp.proxy_domains") or [])
               if str(d).strip()]
    head = ("// LiteratureHub 生成的 PAC:只有名单内的出版商走代理,其余直连。\n"
            "// 机构权限多按 IP 给,走代理会丢权限;IOP 这类必须代理的才列进名单。\n")
    if not proxy or not domains:
        return head + 'function FindProxyForURL(url, host) { return "DIRECT"; }\n'
    netloc = urlparse(proxy).netloc or proxy
    if "*" in domains:
        rules = "true /* * = 全部走代理 */"
    else:
        rules = " || ".join(
            f'dnsDomainIs(host, "{d}") || dnsDomainIs(host, ".{d}")'
            if d.startswith(".")
            else f'host === "{d}" || dnsDomainIs(host, ".{d}")'
            for d in domains)
    return (head
            + "function FindProxyForURL(url, host) {\n"
            + "  host = host.toLowerCase();\n"
            + f"  if ({rules}) return \"PROXY {netloc}\";\n"
            + "  return \"DIRECT\";\n}\n")


def pac_url(cfg) -> str | None:
    """本服务提供的 PAC 地址;没配 proxy 就返回 None(不干预)。"""
    if not (cfg.get("connectors.cdp.proxy") or "").strip():
        return None
    port = int(cfg.get("app.port", 8765) or 8765)
    return f"http://127.0.0.1:{port}/proxy.pac"
