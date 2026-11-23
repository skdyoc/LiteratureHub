#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载 mihomo(无 GUI 代理内核)到 tools/mihomo/,供 LiteratureHub 按需启停。

用法:
    python scripts/setup_mihomo.py                 # 自动识别平台并下载最新版
    python scripts/setup_mihomo.py --proxy http://127.0.0.1:7890
    python scripts/setup_mihomo.py --mirror https://ghfast.top   # GitHub 加速镜像
    python scripts/setup_mihomo.py --tag v1.19.3   # 指定版本

为什么是脚本而不是直接打包二进制:
  - 各平台二进制不同(win/mac/linux,amd64/arm64),仓库里塞一堆不合适;
  - 代理内核更新频繁,让用户自己拿最新版更安全。

下载完成后你还需要:
  1. 把你的订阅配置放成 tools/mihomo/config.yaml(mixed-port 与配置里的 port 一致);
  2. 在 config/config.local.json 里填 connectors.cdp.proxy 与 proxy_autostart。
详见 tools/mihomo/README.md。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = "MetaCubeX/mihomo"
ROOT = Path(__file__).resolve().parents[1]
DEST_DIR = ROOT / "tools" / "mihomo"

# (system, machine) -> release 资产名
ASSETS = {
    ("Windows", "AMD64"): "mihomo-windows-amd64.exe",
    ("Windows", "x86"): "mihomo-windows-386.exe",
    ("Windows", "ARM64"): "mihomo-windows-arm64.exe",
    ("Darwin", "arm64"): "mihomo-darwin-arm64",
    ("Darwin", "x86_64"): "mihomo-darwin-amd64",
    ("Linux", "x86_64"): "mihomo-linux-amd64",
    ("Linux", "aarch64"): "mihomo-linux-arm64",
    ("Linux", "armv7l"): "mihomo-linux-armv7",
}


def pick_asset() -> str:
    key = (platform.system(), platform.machine())
    name = ASSETS.get(key)
    if name:
        return name
    # 常见别名归一化
    sysname, machine = key
    machine = {"AMD64": "x86_64", "amd64": "x86_64",
               "arm64": "aarch64"}.get(machine, machine)
    for (s, m), v in ASSETS.items():
        if s == sysname and m.lower().replace("_", "") == machine.lower().replace("_", ""):
            return v
    raise SystemExit(
        f"[x] 未识别的平台 {key}。请手动下载:"
        f"https://github.com/{REPO}/releases\n"
        f"    并把对应文件放进 {DEST_DIR}")


def _opener(proxy: str | None):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        # 环境里若已设代理就沿用,否则直连
        handlers.append(urllib.request.ProxyHandler())
    return urllib.request.build_opener(*handlers)


def latest_tag(opener) -> str:
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": "LiteratureHub-setup"})
    with opener.open(req, timeout=30) as r:
        return json.load(r)["tag_name"]


def download(url: str, dest: Path, opener) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "LiteratureHub-setup"})
    with opener.open(req, timeout=180) as r, dest.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total:
                pct = got * 100 // total
                print(f"\r    下载中 {pct:3d}%  ({got//1024} KB)", end="", flush=True)
    print()


def main() -> int:
    ap = argparse.ArgumentParser(description="下载 mihomo 代理内核")
    ap.add_argument("--proxy", help="下载时使用的代理,如 http://127.0.0.1:7890")
    ap.add_argument("--mirror", help="GitHub 加速前缀,如 https://ghfast.top")
    ap.add_argument("--tag", help="指定版本,如 v1.19.3;默认取最新")
    args = ap.parse_args()

    DEST_DIR.mkdir(parents=True, exist_ok=True)
    asset = pick_asset()
    print(f"平台: {platform.system()} / {platform.machine()}")
    print(f"内核: {asset}")
    print(f"目标: {DEST_DIR}")

    opener = _opener(args.proxy or os.environ.get("HTTPS_PROXY"))
    tag = args.tag
    if not tag:
        try:
            tag = latest_tag(opener)
            print(f"最新版本: {tag}")
        except Exception as e:
            print(f"[!] 取最新版本失败({e});请用 --tag 指定,例如 --tag v1.19.3")
            return 1

    base = f"https://github.com/{REPO}/releases/download/{tag}/{asset}"
    url = f"{args.mirror.rstrip('/')}/{base}" if args.mirror else base
    dest = DEST_DIR / asset
    print(f"下载: {url}")
    try:
        download(url, dest, opener)
    except urllib.error.HTTPError as e:
        print(f"[x] HTTP {e.code}。可能该版本没有这个资产,或需要代理/镜像重试。")
        return 1
    except Exception as e:
        print(f"[x] 下载失败: {type(e).__name__}: {e}")
        print("    国内网络通常需要代理(--proxy)或镜像(--mirror)。")
        return 1

    if platform.system() != "Windows":
        dest.chmod(dest.stat().st_mode | stat.S_IEXEC)
    size = dest.stat().st_size
    print(f"[ok] 已保存 {dest.name} ({size//1024//1024} MB)")

    print("\n接下来:")
    print("  1) 把你的订阅配置放成  tools/mihomo/config.yaml")
    print("     (确认其中 mixed-port 与 config.local.json 的 proxy_autostart.port 一致)")
    print("  2) 在 config/config.local.json 里填:")
    print('       "proxy": "http://127.0.0.1:7890",')
    print('       "proxy_autostart": { "exe": "tools/mihomo/%s", "port": 7890, ... }'
          % dest.name)
    print("  3) 自检:  curl -x http://127.0.0.1:7890 -I https://www.google.com")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
