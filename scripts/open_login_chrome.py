# -*- coding: utf-8 -*-
"""打开「带登录态」的 CDP 浏览器 —— 批处理用的就是同一个。

为什么登录态在这里,而不是你的日常 Chrome
    Chrome 136 起对**默认资料目录**禁用 --remote-debugging-port(防 cookie
    被别的程序读走)。本机 Chrome 153 实测:直接开端口无效;写机器级策略
    RemoteDebuggingAllowed 也无效;复制/junction 到别的路径,Chrome 会把
    ABE(v20)加密的 cookie 判为解不开并**直接删除**(实测,教训惨重)。
    所以本项目采用技能们(skills/*-cdp)的做法:**路径固定的非默认资料目录
    + CDP**,登录态就持久留在这个目录里。

    项目配置的那个目录(connectors.cdp.user_data_dir,默认 data/cdp_profile2)
    就是它:里面有 AIAA / Springer / SAGE / SSRN / IOP / Wiley /
    ScienceDirect / MDPI 等站点的登录 cookie。付不了费的出版商(例如 ASME
    没有机构订阅时),在**这个窗口里登录一次**即可,cookie 会一直留着,
    后续所有批次都直接用。

用法
    python scripts/open_login_chrome.py                 # 起/接上,看状态
    python scripts/open_login_chrome.py --open https://doi.org/10.1115/1.0000000
    python scripts/open_login_chrome.py --open https://asmedigitalcollection.asme.org/
    python scripts/open_login_chrome.py --logins        # 只看各出版商登录态

要点
    · 已开着 -> 直接接上(不新起窗口),批处理跑完也**不会关**你的窗口;
    · 批处理只在它里面"借"一个新标签干活,干完归还,不动你看的标签页;
    · 「关闭后台服务」只关专用实例,这个窗口留给你。

Windows 用户直接双击:scripts\\open-login-chrome.bat
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lithub.config import Config                                # noqa: E402
from lithub.connectors import cdp as cdp_mod                    # noqa: E402


def open_tab(port: int, url: str) -> str:
    """浏览器级 CDP 新开标签(不用 Target.createTarget 会抢你正在看的页)。"""
    import urllib.request
    import websocket
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version",
                                timeout=10) as r:
        ws_url = json.load(r)["webSocketDebuggerUrl"]
    ws = websocket.create_connection(ws_url, timeout=30, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": "Target.createTarget",
                            "params": {"url": url}}))
        for _ in range(50):
            m = json.loads(ws.recv())
            if m.get("id") == 1:
                return (m.get("result") or {}).get("targetId", "?")
    finally:
        ws.close()
    return "?"


def status(dl) -> None:
    """打印这个目录里有哪些出版商的登录 cookie(只数域名,不读值)。"""
    import websocket
    try:
        ws = websocket.create_connection(dl._page_target_ws(), timeout=30,
                                        suppress_origin=True)
    except Exception as e:
        print(f"    (连不上页面目标: {type(e).__name__})")
        return
    try:
        ck = dl.send(ws, "Storage.getCookies").get("cookies", [])
    finally:
        ws.close()
    known = []
    key = ("aiaa", "asme", "springer", "sagepub", "ssrn", "iop", "wiley",
           "sciencedirect", "mdpi", "elsevier", "aip", "nature", "science",
           "ieee", "tandfonline", "copernicus")
    by = {}
    for c in ck:
        dom = c.get("domain", "")
        if any(k in dom for k in key):
            by[dom] = by.get(dom, 0) + 1
    print(f"    浏览器可用 cookie 共 {len(ck)} 条;出版商相关 {len(by)} 个域名:")
    for dom, n in sorted(by.items(), key=lambda x: -x[1])[:14]:
        print(f"      {dom:44s} {n}")
    if not by:
        print("      (没有出版商 cookie —— 在这个窗口里登录一次即可)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--open", default="", help="起来后新开标签打开该地址")
    ap.add_argument("--logins", action="store_true", help="只列出各站点登录态")
    ap.add_argument("--port", type=int, default=None)
    a = ap.parse_args()

    cfg = Config.load()
    prof = cfg.resolve_data_path(cfg.get("connectors.cdp.user_data_dir",
                                         "data/cdp_profile2"))
    port = a.port or int(cfg.get("connectors.cdp.debug_port", 9222))
    dl = cdp_mod.CdpDownloader(cfg.get("connectors.cdp.chrome_path"), prof,
                               port, cfg.get("connectors.cdp.proxy"))
    dl.start()
    print(f"CDP 就绪 http://127.0.0.1:{dl.port}"
          f"  ({'接上已在运行的实例' if dl._attached else '新起了一个窗口'})")
    print(f"    资料目录: {prof}   ← 登录态就存在这里")
    status(dl)
    if a.open:
        print(f"    已新开标签: {a.open}  (target {open_tab(dl.port, a.open)})")


if __name__ == "__main__":
    main()
