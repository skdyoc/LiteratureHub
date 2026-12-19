#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_downloader 命令行工具

用法示例:
    python downloader_cli.py check --email you@university.edu
    python downloader_cli.py query 10.1038/s41586-020-2649-2 --email you@university.edu
    python downloader_cli.py download 10.1038/s41586-020-2649-2 -o pdfs --email you@university.edu
    python downloader_cli.py batch dois.txt -o pdfs --email you@university.edu --delay 1.0

邮箱解析优先级: --email 参数 > 环境变量 UNPAYWALL_EMAIL > 报错。
日志输出到 stderr，结果输出到 stdout。
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

# Windows 控制台默认 GBK，强制 UTF-8 输出避免 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 让脚本在任意工作目录都能找到项目根目录下的包(本文件是独立版 downloader_cli.py 的原样拷贝,
# 只把下面这段导入改成了 LiteratureHub 里的位置 lithub/connectors/literature_downloader)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lithub.connectors.literature_downloader import (
    MultiSourceDownloader,
    SciHubDownloader,
    UnpaywallClient,
    VPNDetector,
    ProxyManager,
)

# 已知开放获取的 DOI，用于 check 的 Unpaywall 连通性测试
_CHECK_DOI = "10.1038/s41586-020-2649-2"


def setup_logging(verbose: bool = False):
    """日志输出到 stderr，不污染 stdout 的结果输出"""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )


def resolve_email(args) -> str:
    """邮箱解析: --email > 环境变量 UNPAYWALL_EMAIL > 报错退出"""
    email = (getattr(args, "email", None) or "").strip() \
        or (os.environ.get("UNPAYWALL_EMAIL") or "").strip()

    if not email:
        print(
            "错误: 未提供 Unpaywall 邮箱。请使用 --email you@university.edu "
            "或设置环境变量 UNPAYWALL_EMAIL。",
            file=sys.stderr,
        )
        sys.exit(2)
    return email


def build_proxy_manager(proxy_url: str = None, auto_detect: bool = False):
    """根据 --proxy 参数或自动检测构建 ProxyManager，返回 (manager, 描述)"""
    if proxy_url:
        parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 7890
        pm = ProxyManager(default_proxies=[{
            "name": "cli-proxy", "host": host, "port": port
        }])
        return pm, f"{host}:{port}"

    if auto_detect:
        print("未指定 --proxy，尝试自动检测本机代理...", file=sys.stderr)
        detected = VPNDetector().detect()
        if detected:
            parsed = urlparse(detected.proxy_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or 7890
            print(f"检测到代理: {detected.proxy_type} {detected.proxy_url}",
                  file=sys.stderr)
            pm = ProxyManager(default_proxies=[{
                "name": detected.proxy_type, "host": host, "port": port
            }])
            return pm, detected.proxy_url

    return None, None


# ---------------------------------------------------------------- 子命令实现

def cmd_check(args):
    """镜像连通性检测 + Unpaywall 连通性检测"""
    email = resolve_email(args)

    print("=" * 60)
    print("1) SciHub 镜像连通性检测（并发）...")
    print("=" * 60)
    proxies = None
    if args.proxy:
        pm, _ = build_proxy_manager(proxy_url=args.proxy)
        if pm:
            best = pm.select_best_proxy()
            if best:
                proxies = {"http": best.proxy_url, "https": best.proxy_url}

    results = SciHubDownloader.check_mirrors(timeout=args.timeout, proxies=proxies)
    ok_count = 0
    for r in results:
        status = "OK  " if r["ok"] else "FAIL"
        latency = f"{r['latency_ms']:.0f}ms" if r["ok"] else "-"
        print(f"  [{status}] {r['mirror']:<22} {latency:>8}  {r['detail']}")
        if r["ok"]:
            ok_count += 1
    print(f"  可用镜像: {ok_count}/{len(results)}")

    print()
    print("=" * 60)
    print("2) Unpaywall API 连通性检测...")
    print("=" * 60)
    try:
        client = UnpaywallClient(email=email)
        result = client.query(_CHECK_DOI)
        if result is not None:
            print(f"  OK   查询成功: is_oa={result.is_oa}, "
                  f"has_pdf={result.has_pdf}, pdf_url={result.pdf_url}")
        else:
            print("  FAIL 查询失败（HTTP 422 多为邮箱非法，404 为 DOI 不存在）")
    except ValueError as e:
        print(f"  FAIL {e}")

    return 0


def cmd_query(args):
    """查询 DOI 的开放获取状态"""
    email = resolve_email(args)
    client = UnpaywallClient(email=email)
    result = client.query(args.doi)

    if result is None:
        print(json.dumps({"doi": args.doi, "found": False},
                         ensure_ascii=False, indent=2))
        return 1

    info = {
        "doi": args.doi,
        "found": True,
        "title": result.title,
        "journal": result.journal,
        "year": result.year,
        "is_oa": result.is_oa,
        "has_pdf": result.has_pdf,
        "pdf_url": result.pdf_url,
        "oa_location_count": len(result.oa_locations),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_download(args):
    """下载单篇文献"""
    email = resolve_email(args)
    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    pm, proxy_desc = build_proxy_manager(proxy_url=args.proxy, auto_detect=True)
    if args.no_scihub:
        pm = None
        print("--no-scihub: 仅使用 Unpaywall", file=sys.stderr)
    elif proxy_desc:
        print(f"SciHub 将使用代理: {proxy_desc}", file=sys.stderr)
    else:
        print("提示: 未检测到代理，SciHub 通道不可用，仅使用 Unpaywall。"
              "可用 --proxy http://127.0.0.1:7890 指定代理。", file=sys.stderr)

    downloader = MultiSourceDownloader(
        email=email,
        proxy_manager=pm,
        output_dir=str(output_dir),
    )

    result = downloader.download(
        args.doi,
        try_scihub=not args.no_scihub,
        max_retries=args.max_retries,
    )

    info = result.to_dict()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if result.success else 1


def cmd_batch(args):
    """批量下载（每行一个 DOI，# 开头为注释）"""
    email = resolve_email(args)
    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    doi_list = []
    for line in Path(args.file).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            doi_list.append(line)

    if not doi_list:
        print(f"错误: {args.file} 中没有有效的 DOI", file=sys.stderr)
        sys.exit(2)

    print(f"共 {len(doi_list)} 个 DOI", file=sys.stderr)

    pm, _ = build_proxy_manager(proxy_url=args.proxy, auto_detect=True)
    downloader = MultiSourceDownloader(
        email=email,
        proxy_manager=pm,
        output_dir=str(output_dir),
    )

    failures = []

    def progress(current, total, result):
        mark = "OK  " if result.success else "FAIL"
        src = result.source.value
        print(f"[{current}/{total}] [{mark}] {result.doi}  来源={src}  "
              f"{result.pdf_path or result.error or ''}")
        if not result.success:
            failures.append(result.doi)
        sys.stdout.flush()

    downloader.download_batch(doi_list, delay=args.delay,
                              progress_callback=progress)

    stats = downloader.get_stats()
    print(json.dumps({"stats": stats, "failed_dois": failures},
                     ensure_ascii=False, indent=2))
    return 1 if failures else 0


# ---------------------------------------------------------------- 参数解析

def main():
    parser = argparse.ArgumentParser(
        prog="downloader_cli",
        description="独立论文下载工具（Unpaywall 优先 + SciHub 兜底）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    # check
    p = sub.add_parser("check", help="检测 SciHub 镜像与 Unpaywall 连通性")
    p.add_argument("--email", help="Unpaywall 邮箱（默认读环境变量 UNPAYWALL_EMAIL）")
    p.add_argument("--proxy", help="检测镜像时使用的代理 URL")
    p.add_argument("--timeout", type=float, default=10.0,
                   help="单镜像检测超时秒数（默认 10）")
    p.set_defaults(func=cmd_check)

    # query
    p = sub.add_parser("query", help="查询 DOI 的开放获取状态")
    p.add_argument("doi", help="论文 DOI")
    p.add_argument("--email", help="Unpaywall 邮箱")
    p.set_defaults(func=cmd_query)

    # download
    p = sub.add_parser("download", help="下载单篇文献")
    p.add_argument("doi", help="论文 DOI")
    p.add_argument("-o", "--output", default="./pdfs", help="输出目录（默认 ./pdfs）")
    p.add_argument("--email", help="Unpaywall 邮箱")
    p.add_argument("--no-scihub", action="store_true",
                   help="禁用 SciHub，仅使用 Unpaywall")
    p.add_argument("--proxy", help="SciHub 使用的代理 URL（不指定则自动检测）")
    p.add_argument("--max-retries", type=int, default=2,
                   help="SciHub 最大重试次数（默认 2）")
    p.set_defaults(func=cmd_download)

    # batch
    p = sub.add_parser("batch", help="批量下载（文件每行一个 DOI，# 为注释）")
    p.add_argument("file", help="DOI 列表文件路径")
    p.add_argument("-o", "--output", default="./pdfs", help="输出目录（默认 ./pdfs）")
    p.add_argument("--email", help="Unpaywall 邮箱")
    p.add_argument("--delay", type=float, default=1.0,
                   help="每篇下载间隔秒数（默认 1.0）")
    p.add_argument("--proxy", help="SciHub 使用的代理 URL（不指定则自动检测）")
    p.set_defaults(func=cmd_batch)

    args = parser.parse_args()
    setup_logging(args.verbose)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
