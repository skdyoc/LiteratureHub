"""Command line interface: ``python -m lithub <command> ...``.

Every command supports ``--json`` (stdout is exactly one JSON document;
diagnostics/logs go to stderr) and write commands support ``--dry-run``.
Read-only commands (version / doctor / search / paper / verify / migrate
--check) use ``bootstrap(mode="read")`` and work while another process holds
the write lock.  Mutating commands prefer the running service (via its
authenticated API) where an endpoint exists; otherwise they require the OS
write lock and report the live holder (pid/host/started_at) instead of
touching the database.

Exit codes: 0 ok, 1 failed, 2 usage, 3 lock/service conflict, 4 refused by a
safety gate, 5 target not found, 6 not configured / missing dependency.
"""
from __future__ import annotations

import argparse
from contextvars import ContextVar
import contextlib
import io
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_LOCK = 3
EXIT_REFUSED = 4
EXIT_NOT_FOUND = 5
EXIT_UNCONFIGURED = 6
EXIT_NOT_IMPLEMENTED = 7

COMMANDS = ("serve", "desktop", "selftest", "version", "libraries", "doctor", "search",
            "paper", "import", "backup", "restore", "verify", "repair",
            "migrate", "recover-copy", "quality", "portable", "links", "unlock", "client", "acquire", "task", "tool", "mcp")

EXIT_CODES_HELP = (
    "exit codes: 0 ok | 1 failed | 2 usage | 3 lock/service conflict | "
    "4 refused by safety gate | 5 target not found | 6 not configured")


class CliError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_FAIL,
                 details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details


class _CliUsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never sys.exit inside the library API
        raise _CliUsageError(message)


# ---------------------------------------------------------------- helpers

def _json(ns) -> bool:
    return bool(getattr(ns, "json", False))


def _dry(ns) -> bool:
    return bool(getattr(ns, "dry_run", False))


def _quiet(ns) -> bool:
    return bool(getattr(ns, "quiet", False))


def _verbose(ns) -> bool:
    return bool(getattr(ns, "verbose", False))


def _emit_json(obj: Any, *, stream=None) -> None:
    target = stream if stream is not None else sys.stdout
    try:
        target.reconfigure(encoding="utf-8")
    except Exception:
        pass
    target.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    target.flush()


def _diag(ns, text: str) -> None:
    if not _quiet(ns):
        print(text, file=sys.stderr, flush=True)


def _redact_nested(value: Any) -> Any:
    from .logging_utils import redact
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_nested(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_nested(v) for v in value)
    if isinstance(value, dict):
        return {k: _redact_nested(v) for k, v in value.items()}
    return value


def _err(ns, code: str, message: str, exit_code: int,
         details: Any = None) -> int:
    from .logging_utils import redact
    message = redact(str(message))
    details = _redact_nested(details)
    try:
        print(f"[ERROR] {message}", file=sys.stderr, flush=True)
    except Exception:
        pass
    if _json(ns):
        _emit_json({"ok": False, "command": getattr(ns, "command", None),
                    "error": {"code": code, "message": message,
                              "details": details}})
    return exit_code


def _root(ns) -> Path:
    from . import config
    raw = getattr(ns, "data_root", None)
    return (Path(raw).resolve() if raw else Path(config.default_root()).resolve())


def _read_cfg(ns, root: Path | None = None):
    from .config import Config
    root_p = root or _root(ns)
    try:
        return Config.load(root_p, write_local=False)
    except Exception as e:
        raise CliError("CONFIG_INVALID",
                       f"cannot read configuration under {root_p}: "
                       f"{type(e).__name__}: {e}", EXIT_FAIL)


_external_api: ContextVar[tuple[str, str] | None] = ContextVar(
    "lithub_cli_external_api", default=None)


def _base_url(cfg) -> str:
    external = _external_api.get()
    if external and external[0]:
        return external[0]
    host = str(cfg.get("app.host", "127.0.0.1"))
    port = int(cfg.get("app.port", 8765) or 8765)
    return f"http://{host}:{port}"


def _service_alive(cfg) -> bool:
    from .desktop import _service_identity_matches, alive
    base = _base_url(cfg)
    if _external_api.get() is None and not alive(base):
        return False
    if not _service_identity_matches(base, cfg.root):
        raise CliError("SERVICE_IDENTITY_MISMATCH",
                       "无法验证服务的数据根身份", EXIT_REFUSED)
    return True


def _service_token(root: Path, role: str = "cli_owner") -> str:
    external = _external_api.get()
    if external is not None:
        return external[1]
    try:
        from .auth.owner import load_owner_credentials
        return load_owner_credentials(root).token(role)
    except Exception as e:
        raise CliError(
            "OWNER_CREDENTIAL_UNAVAILABLE",
            f"无法读取 {role} 凭据 ({type(e).__name__}: {e});"
            " 服务停止且无写锁时运行 `lithub client recover-owner`",
            EXIT_UNCONFIGURED)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(method: str, url: str, token: str | None = None,
          body: Any = None, timeout: float = 120.0,
          headers: dict[str, str] | None = None) -> tuple[int, Any]:
    headers = dict(headers or {})
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else None
            except ValueError:
                parsed = raw.decode("utf-8", "replace")
            return r.status, parsed
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return e.code, parsed
    except Exception as e:
        raise CliError("NETWORK_ERROR", f"{type(e).__name__}: {e}", EXIT_FAIL)


def _http_failure(ns, status: int, body: Any) -> int:
    code = f"HTTP_{status}"
    message = ""
    details = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code") or code
        message = err.get("message") or ""
        details = err.get("details")
    elif body is not None:
        message = str(body)[:500]
    if status in (401, 403):
        ec = EXIT_REFUSED
    elif status == 404:
        ec = EXIT_NOT_FOUND
    elif status == 501:
        ec = EXIT_UNCONFIGURED
    elif status == 503:
        ec = EXIT_LOCK
    else:
        ec = EXIT_FAIL
    return _err(ns, code, message or f"HTTP {status}", ec, details)


_TASK_CONFLICT_CODES = {
    "TASK_CONFLICT", "TASK_ACTIVE", "TASK_IDEMPOTENCY_CONFLICT",
    "task_not_active", "request_conflict", "request_already_used",
    "request_already_confirmed", "request_rejected", "request_expired",
    "request_revoked", "TOOL_IDEMPOTENCY_CONFLICT", "idempotency_conflict",
}


def _task_http_failure(ns, status: int, body: Any) -> int:
    """Map task/tool HTTP errors to CLI exit codes (3 conflict, 4 safety, ...)."""
    code = f"HTTP_{status}"
    message = ""
    details = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code") or code
        message = err.get("message") or ""
        details = err.get("details")
    elif body is not None:
        message = str(body)[:500]
    if status in (401, 403):
        ec = EXIT_REFUSED
    elif status == 404:
        ec = EXIT_NOT_FOUND
    elif status == 501:
        ec = EXIT_UNCONFIGURED
    elif status == 503:
        ec = EXIT_LOCK
    elif status == 422:
        ec = EXIT_USAGE
    elif status == 409:
        ec = EXIT_REFUSED if code in ("TASK_INSPECTION_REQUIRED",) else EXIT_LOCK
    elif status == 400:
        if code in ("batch_disabled", "batch_too_large"):
            ec = EXIT_REFUSED
        elif code in ("invalid_arguments",):
            ec = EXIT_USAGE
        else:
            ec = EXIT_FAIL
    elif status == 504:
        ec = EXIT_FAIL
    else:
        ec = EXIT_FAIL
    return _err(ns, code, message or f"HTTP {status}", ec, details)


def _lock_holder_details(probe: dict) -> dict:
    return {"lock_path": probe.get("path"), "holder": probe.get("holder")}


def _require_lock_free(ns, root: Path) -> None:
    from .core.lock import describe_holder, probe_lock
    probe = probe_lock(root)
    if probe.get("exists") and probe.get("held") is not False:
        holder = probe.get("holder")
        raise CliError(
            "LOCK_HELD",
            "写锁被活进程持有: " + describe_holder(holder if probe.get("held") else None)
            + "（服务可能在运行；请先停止它或改用对应 API/命令）",
            EXIT_LOCK, _lock_holder_details(probe))


def _apply_target_guard(ns, db_path: Path, what: str, *,
                        allow_real_data: bool,
                        require_exists: bool = True) -> int | None:
    """Refuse missing / protected-real targets BEFORE taking a write lock.

    ``restore`` / ``repair --apply`` / ``migrate --apply`` used to acquire the
    write lease first, which created ``data/.lithub.lock`` even on an empty
    root or before the real-library guard could refuse.  Return an exit code
    when refused, otherwise ``None`` to proceed.  ``require_exists=False`` is
    for restore targets, which may validly not exist yet.
    """
    if require_exists and not db_path.is_file():
        message = f"database not found: {db_path}"
        out = {"ok": False, "command": getattr(ns, "command", None),
               "status": "not_found", "db_path": str(db_path),
               "error": {"code": "DB_NOT_FOUND", "message": message,
                         "details": {"db_path": str(db_path)}}}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[ERROR] {message}", file=sys.stderr, flush=True)
        return EXIT_NOT_FOUND
    if not allow_real_data:
        try:
            from .migrations.v1_to_v2 import _is_real_library
            protected = _is_real_library(db_path)
        except Exception:
            protected = False
        if protected:
            message = (f"refusing to {what} the real library database "
                       f"{db_path} without allow_real_data=True "
                       "(use --allow-real-data)")
            out = {"ok": False, "command": getattr(ns, "command", None),
                   "status": "refused", "db_path": str(db_path),
                   "error": {"code": "REAL_LIBRARY_REFUSED",
                             "message": message,
                             "details": {"db_path": str(db_path)}}}
            if _json(ns):
                _emit_json(out)
            else:
                print(f"[ERROR] {message}", file=sys.stderr, flush=True)
            return EXIT_REFUSED
    return None


def _classify_result(res: dict, *, default_exit: int = EXIT_FAIL
                     ) -> tuple[int, str, str, Any]:
    """(exit_code, error code, message, details) for a maintenance/migration result."""
    status = str(res.get("status") or "")
    code = str(res.get("code") or "")
    message = ""
    details = None
    errs = res.get("errors")
    if isinstance(errs, list) and errs:
        first = errs[0]
        if isinstance(first, dict):
            code = str(first.get("code") or code)
            message = str(first.get("message") or "")
            details = {"errors": errs[:20]}
        else:
            message = str(first)
            details = {"errors": errs[:20]}
    if res.get("ok"):
        return EXIT_OK, code, message, details
    if code in ("DB_NOT_FOUND", "MANIFEST_MISSING") or status == "not_found":
        ec = EXIT_NOT_FOUND
    elif status == "refused" or code == "REAL_LIBRARY_REFUSED":
        ec = EXIT_REFUSED
    elif status == "lock_busy" or status == "held":
        ec = EXIT_LOCK
    else:
        ec = default_exit
    if not message:
        message = str(res.get("message") or res.get("detail") or
                      (f"{res.get('command', 'maintenance')} failed "
                       f"({status or 'failed'})").strip())
    if not code:
        code = ("REFUSED" if ec == EXIT_REFUSED else
                "DB_NOT_FOUND" if ec == EXIT_NOT_FOUND else
                "LOCK_HELD" if ec == EXIT_LOCK else "FAILED")
    if status == "held":
        details = {"lock_path": res.get("lock_path"), "holder": res.get("holder")}
    elif details is None:
        details = res
    return ec, code, message, details


def _err_from_result(ns, res: dict, *, default_exit: int = EXIT_FAIL) -> int:
    ec, code, message, details = _classify_result(res, default_exit=default_exit)
    if ec == EXIT_OK:
        return EXIT_OK
    return _err(ns, code, message, ec, details)


def _emit_result(ns, res: dict, command: str, *, extra: dict | None = None,
                 default_exit: int = EXIT_FAIL) -> int:
    """Single stdout JSON result (with error envelope when not ok) + stderr message."""
    ec, code, message, details = _classify_result(res, default_exit=default_exit)
    out = {"command": command, **(extra or {}), **res}
    out.setdefault("ok", ec == EXIT_OK)
    if ec != EXIT_OK:
        out["error"] = {"code": code, "message": message, "details": details}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[ERROR] {message}", file=sys.stderr, flush=True)
        return ec
    if _json(ns):
        _emit_json(out)
    return ec


# ---------------------------------------------------------------- parser

def build_parser() -> _Parser:
    common = _Parser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="输出恰好一个 JSON 文档到 stdout(日志走 stderr)")
    common.add_argument("--verbose", action="store_true",
                        default=argparse.SUPPRESS, help="详细日志到 stderr")
    common.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS,
                        help="压掉非错误提示")
    common.add_argument("--data-root", default=argparse.SUPPRESS,
                        help="数据根目录(默认: 程序所在目录/项目根)")
    common.add_argument("--allow-real-data", action="store_true",
                        default=argparse.SUPPRESS,
                        help="显式允许操作真实 data/library5r.db(危险；默认拒绝)")
    common.add_argument("--dry-run", action="store_true",
                        default=argparse.SUPPRESS,
                        help="只校验/预览，不写入任何东西")
    common.add_argument("--api-url", default=argparse.SUPPRESS,
                        help="外部 API 服务地址（也可用 LITHUB_API_URL）")
    common.add_argument("--api-token", default=argparse.SUPPRESS,
                        help="外部 Bearer token（也可用 LITHUB_API_TOKEN，不写入配置）")

    ap = _Parser(prog="lithub", parents=[common], allow_abbrev=False,
                 formatter_class=argparse.RawDescriptionHelpFormatter,
                 description="LiteratureHub 2.0 本地文献管理命令行",
                 epilog=EXIT_CODES_HELP + "\n\n"
                        "常用: lithub doctor --json | lithub search 关键词 | "
                        "lithub version | lithub migrate --check")
    sub = ap.add_subparsers(dest="command", metavar="{serve,desktop,selftest,"
                                                   "version,libraries,doctor,search,paper,"
                                                   "import,backup,restore,verify,"
                                                   "repair,migrate,recover-copy,quality,portable,links,unlock,client,"
                                                   "acquire,task,tool,mcp}")

    def add(name: str, **kw):
        p = sub.add_parser(name, parents=[common], allow_abbrev=False, **kw)
        return p

    # -- entry points
    p = add("serve", help="前台启动 HTTP 服务(写模式 + 单写锁)")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)

    p = add("desktop", help="启动桌面 app 窗口(默认命令)")
    p.add_argument("--choose-library", action="store_true", help="查找并选择本机文献库")
    p.add_argument("--ui", default=None, help="app(默认) 或 none")
    p.add_argument("--no-browser", action="store_true",
                   help="兼容旧参数: 只起服务,不开界面(等同 --ui none)")
    p.add_argument("--selftest", action="store_true", help="安装自检后退出")

    add("selftest", help="安装自检(不改数据；首次运行会生成 config.local.json)")

    add("libraries", help="只读列出本机文献库，--data-root 可限制查找目录")
    add("version", help="打印产品 / API / schema / config / protocol 版本")

    p = add("doctor", help="只读诊断(16 项检查；锁忙时也可运行)")
    p.add_argument("--full", action="store_true",
                   help="对资产做完整哈希校验(大库较慢)")

    # -- core
    p = add("search", help="只读全文检索(word / substring)")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--mode", choices=("word", "substring"), default="word")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--year", type=int, default=None)
    p.add_argument("--kind", choices=("article", "thesis", "conference", "other"),
                   default=None)
    p.add_argument("--tag", default="")
    p.add_argument("--group", type=int, default=None)
    p.add_argument("--sort", default="updated_desc")
    p.add_argument("--has-pdf", dest="has_pdf", action="store_true", default=None)
    p.add_argument("--no-pdf", dest="has_pdf", action="store_false")
    p.add_argument("--has-md", dest="has_md", action="store_true", default=None)
    p.add_argument("--no-md", dest="has_md", action="store_false")

    p = add("paper", help="只读查看一篇文献详情")
    p.add_argument("paper_id", type=int)

    p = add("import", help="非破坏导入目录(优先经运行中的服务)")
    p.add_argument("root", help="文献树根目录(只读扫描)")
    p.add_argument("--no-enrich", action="store_true",
                   help="不联网补全元数据(离线)")
    p.add_argument("--report-md", default="")
    p.add_argument("--report-json", default="")

    # -- maintenance
    p = add("backup", help="创建 SQLite 在线备份 + manifest(不修改源库)")
    p.add_argument("--label", default="manual")
    p.add_argument("--backup-dir", default=None)
    p.add_argument("--no-assets", action="store_true")

    p = add("restore", help="从备份恢复数据库(默认 db+assets)")
    p.add_argument("backup_dir")
    p.add_argument("--target-db", default=None)
    p.add_argument("--mode", choices=("db+assets", "db"), default="db+assets")
    p.add_argument("--backup-parent", default=None)

    p = add("verify", help="校验库或备份(只读)")
    p.add_argument("--backup-dir", default=None)
    p.add_argument("--quick", action="store_true",
                   help="跳过对资产文件的完整哈希校验")
    p.add_argument("--include-unreferenced", action="store_true")

    p = add("repair", help="修复派生索引状态(默认预览；--apply 先备份再修)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--backup-dir", default=None)

    p = add("quality", help="只读检查 PDF 可读性、附件和正文覆盖")
    p.add_argument("--quick", action="store_true", help="跳过附件哈希复核")
    p = add("portable", help="创建可独立使用的换机副本，默认只预检")
    p.add_argument("--target", required=True)
    p.add_argument("--plan-id", default="")
    p.add_argument("--apply", action="store_true")

    p = add("links", help="离线列出、核验、重新定位外部文件")
    p.add_argument("action", choices=("list", "check", "relocate"))
    p.add_argument("--asset-id", action="append", dest="asset_ids", help="限定文件标识，可重复")
    p.add_argument("--old-root", help="原文件目录")
    p.add_argument("--new-root", help="新的对应目录")
    p.add_argument("--verified-only", action="store_true", help="只重连内容完全匹配的文件")
    p.add_argument("--plan-id", help="上次预览返回的 plan_id")
    p.add_argument("--apply", action="store_true", help="应用已核实的重新定位方案")

    p = add("recover-copy", help="检查 v1 库并在新目录创建升级副本，默认仅预检")
    p.add_argument("--target", required=True, help="独立的新目录或空目录")
    p.add_argument("--original-root", help="离线备份中原先记录的库根，仅用于匹配路径")
    p.add_argument("--plan-id", help="预检返回的 plan_id")
    p.add_argument("--accept-file", action="append", default=[], metavar="ID=SHA256",
                   help="采用指定附件的磁盘版本，可重复填写")
    p.add_argument("--apply", action="store_true", help="执行已确认的预检方案")

    p = add("migrate", help="schema v1 -> v2 迁移检查/执行(--check | --apply)")
    p.add_argument("--check", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--backup-dir", default=None)

    p = add("unlock", help="查看/清理残留写锁(只清已释放的 OS 锁)")
    p.add_argument("--force", action="store_true")

    # -- client management
    p = add("client", help="API 客户端与 owner 凭据管理")
    csub = p.add_subparsers(dest="client_cmd",
                            metavar="{list,create,revoke,rotate,recover-owner}")
    csub.add_parser("list", parents=[common], allow_abbrev=False,
                    help="列出 API 客户端(不含 token)")
    pc = csub.add_parser("create", parents=[common], allow_abbrev=False,
                         help="创建外部客户端(明文 token 只显示一次)")
    pc.add_argument("--name", required=True)
    pc.add_argument("--scopes", nargs="*", default=None,
                    help="scope 列表(默认 read；可选 read tools:read tools:write "
                         "tools:confirm admin)")
    csub.add_parser("revoke", parents=[common], allow_abbrev=False,
                    help="吊销客户端").add_argument("client_id")
    csub.add_parser("rotate", parents=[common], allow_abbrev=False,
                    help="轮换 token(旧 token 立即失效)").add_argument("client_id")
    csub.add_parser("recover-owner", parents=[common], allow_abbrev=False,
                    help="离线恢复 owner 凭据(需服务停止/无写锁/真实 TTY/确认)")

    # -- 2.0-b2 persistent tasks / acquire / AI tools
    p = add("acquire", help="获取文献 PDF(创建持久 acquire 任务;可经服务或离线执行)")
    p.add_argument("--paper-id", type=int, action="append", default=[],
                   help="文献 id(可重复)")
    p.add_argument("--paper-ids", default="",
                   help="逗号/空格分隔的文献 id 列表")
    p.add_argument("--chain", action="append", help="获取链路名，可按尝试顺序重复指定")
    p.add_argument("--convert", action="store_true",
                   help="获取成功后自动转 Markdown")
    p.add_argument("--idempotency-key", default=None)
    p.add_argument("--wait", action="store_true", help="等待任务结束并输出结果")
    p.add_argument("--timeout", type=float, default=600.0,
                   help="--wait / 离线执行的最长等待秒数")

    p = add("task", help="持久任务管理(list/show/events/cancel/retry/cleanup)")
    tsub = p.add_subparsers(dest="task_cmd",
                            metavar="{list,show,cancel,retry,events,cleanup}")
    tp = tsub.add_parser("list", parents=[common], allow_abbrev=False,
                         help="列出持久任务")
    tp.add_argument("--status", default=None)
    tp.add_argument("--type", dest="task_type", default=None)
    tp.add_argument("--paper-id", type=int, default=None)
    tp.add_argument("--limit", type=int, default=50)
    tp.add_argument("--offset", type=int, default=0)
    tp = tsub.add_parser("show", parents=[common], allow_abbrev=False,
                         help="查看任务详情/条目")
    tp.add_argument("task_id", type=int)
    tp = tsub.add_parser("events", parents=[common], allow_abbrev=False,
                         help="任务事件时间线")
    tp.add_argument("task_id", type=int)
    tp.add_argument("--after-id", type=int, default=0)
    tp.add_argument("--limit", type=int, default=200)
    tp = tsub.add_parser("cancel", parents=[common], allow_abbrev=False,
                         help="请求取消任务")
    tp.add_argument("task_id", type=int)
    tp = tsub.add_parser("retry", parents=[common], allow_abbrev=False,
                         help="重试失败/中断条目(CDP 需 --inspection-acknowledged)")
    tp.add_argument("task_id", type=int)
    tp.add_argument("--item-id", dest="item_ids", type=int, action="append",
                    default=None)
    tp.add_argument("--inspection-acknowledged", action="store_true")
    tp.add_argument("--idempotency-key", default=None)
    tp = tsub.add_parser("cleanup", parents=[common], allow_abbrev=False,
                         help="清理任务临时文件(保留 manifest/最终资产)")
    tp.add_argument("task_id", type=int)
    tp.add_argument("--force", action="store_true",
                    help="即使任务需要人工检查也清理临时文件")

    add("mcp", help="通过标准输入输出启动本地只读 MCP 服务")
    p = add("tool", help="AI 工具注册表、调用与人工确认")
    lsub = p.add_subparsers(dest="tool_cmd",
                            metavar="{list,schema,call,confirm}")
    lsub.add_parser("list", parents=[common], allow_abbrev=False,
                    help="列出已注册 AI 工具")
    tp = lsub.add_parser("schema", parents=[common], allow_abbrev=False,
                         help="查看某个工具的 JSON schema/元数据")
    tp.add_argument("name")
    tp = lsub.add_parser("call", parents=[common], allow_abbrev=False,
                         help="调用工具(写操作会返回 pending_confirmation)")
    tp.add_argument("name")
    tp.add_argument("arguments", nargs="?", default=None,
                    help="JSON 参数对象(也可用 --arguments)")
    tp.add_argument("--arguments", dest="arguments_opt", default=None,
                    help="JSON 参数对象")
    tp.add_argument("--idempotency-key", default=None)
    tp = lsub.add_parser("confirm", parents=[common], allow_abbrev=False,
                         help="在真实终端里确认并执行一个 pending 请求")
    tp.add_argument("request_id")
    tp.add_argument("--decision", choices=("approve", "reject"),
                    default="approve")
    tp.add_argument("--reason", default="")
    return ap


def _normalize_argv(argv: list[str]) -> list[str]:
    """Make ``python -m lithub [...]`` and frozen-exe legacy flags work."""
    if not argv:
        return ["desktop"]
    # find the first non-option token (skipping option values)
    skip_next = False
    first = None
    i = 0
    while i < len(argv):
        t = argv[i]
        if skip_next:
            skip_next = False
            i += 1
            continue
        if t in ("--data-root", "--ui", "--json-value", "--api-url", "--api-token"):
            skip_next = True
            i += 1
            continue
        if t.startswith("-"):
            i += 1
            continue
        first = t
        break
    if first in COMMANDS:
        return argv
    # legacy top-level flags (frozen exe compatibility)
    if "--selftest" in argv:
        rest = [x for x in argv if x != "--selftest"]
        return ["selftest"] + rest
    if argv and argv[0] in ("-h", "--help"):
        return argv
    if "--help" in argv or "-h" in argv:
        # e.g. `lithub --ui app --help`: ask for the desktop help
        return ["desktop"] + argv
    return ["desktop"] + argv


# ---------------------------------------------------------------- commands

def _cmd_libraries(ns) -> int:
    from .core.catalog import discover
    roots = [(_root(ns), 4)] if getattr(ns, "data_root", None) else None
    rows = discover(seeds=roots)
    if _json(ns):
        _emit_json({"libraries": rows, "total": len(rows)})
    else:
        for row in rows:
            print(f"{row['name']}  {row['papers']} 篇  {row['last_opened'] or '最近使用未知'}  {row['root']}")
    return EXIT_OK


def _cmd_version(ns) -> int:
    from .versions import version_info
    info = version_info()
    if _json(ns):
        _emit_json(info)
    else:
        print(f"LiteratureHub {info['product']}")
        print(f"  api {info['api']}  schema {info['schema']}  "
              f"config {info['config']}  protocol {info['protocol']}")
    return EXIT_OK


def _cmd_doctor(ns) -> int:
    from .doctor import run_doctor
    rep = run_doctor(_root(ns), full=bool(ns.full),
                     allow_real_data=bool(getattr(ns, "allow_real_data", False)))
    if _json(ns):
        _emit_json(rep)
    else:
        for c in rep["checks"]:
            print(f"  {c['status']:4}  {c['id']:18} {c['detail']}")
        print("doctor: " + ("OK" if rep["ok"] else
                            "FAILED: " + ", ".join(rep["failed"])))
    return EXIT_OK if rep["ok"] else EXIT_FAIL


def _cmd_selftest(ns) -> int:
    from .config import Config
    from . import desktop
    root = _root(ns)
    try:
        cfg = Config.load(root)       # first use creates config.local.json
    except Exception as e:
        return _err(ns, "CONFIG_INVALID", f"{type(e).__name__}: {e}", EXIT_FAIL)
    if _json(ns):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = desktop.selftest(cfg)
        sys.stderr.write(buf.getvalue())
        sys.stderr.flush()
        _emit_json({"ok": code == 0, "command": "selftest",
                    "exit_code": int(code)})
        return int(code)
    return int(desktop.selftest(cfg))


def _cmd_desktop(ns) -> int:
    from . import desktop
    if getattr(ns, "selftest", False):
        return _cmd_selftest(ns)
    args: list[str] = []
    if getattr(ns, "data_root", None):
        # --data-root is a global isolation flag: it must reach the desktop
        # entry point, otherwise the default (real) root would be used.
        args += ["--data-root", str(_root(ns))]
    if getattr(ns, "choose_library", False):
        args.append("--choose-library")
    ui = getattr(ns, "ui", None)
    if ui:
        args += ["--ui", ui]
    if getattr(ns, "no_browser", False):
        args.append("--no-browser")
    if _json(ns):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = desktop.main(args)
        out = buf.getvalue()
        if out:
            sys.stderr.write(out)
            sys.stderr.flush()
        if code == 0:
            _emit_json({"ok": True, "command": "desktop", "exit_code": 0})
        else:
            _emit_json({"ok": False, "command": "desktop",
                        "error": {"code": "DESKTOP_FAILED",
                                  "message": f"desktop exited with code {code}",
                                  "details": {"exit_code": code}}})
        return int(code)
    return int(desktop.main(args))


def _cmd_serve(ns) -> int:
    from .core import bootstrap as core_bootstrap
    from .core.lock import LockError
    root = _root(ns)
    try:
        ctx = core_bootstrap.bootstrap(root, mode="write", command="serve",
                                      allow_real_data=True)
    except LockError as e:
        return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK,
                    {"lock_path": str(root / "data" / ".lithub.lock")})
    try:
        host = ns.host or str(ctx.cfg.get("app.host", "127.0.0.1"))
        port = int(ns.port or ctx.cfg.get("app.port", 8765) or 8765)
        base = f"http://{host}:{port}"
        import uvicorn
        from .main import app
        from .logging_utils import uvicorn_log_config
        lvl = "debug" if _verbose(ns) else "warning"
        if _json(ns):
            # Emit the single JSON document only after uvicorn has actually
            # bound and started: a bind failure must report ok:false, not a
            # stale ok:true "starting" document followed by exit 1.  While
            # serving, route any background worker print() to stderr so
            # stdout stays exactly one JSON document.
            import threading
            import time as _time
            real_stdout = sys.stdout
            sys.stdout = sys.stderr
            try:
                server = uvicorn.Server(uvicorn.Config(
                    app, host=host, port=port, log_level=lvl,
                    log_config=uvicorn_log_config(lvl)))
                outcome: dict[str, Any] = {}

                def _run_server() -> None:
                    try:
                        server.run()
                    except SystemExit as e:
                        outcome["exit"] = e.code
                    except BaseException as e:  # noqa: BLE001 - reported below
                        outcome["error"] = f"{type(e).__name__}: {e}"

                thread = threading.Thread(target=_run_server, daemon=True,
                                          name="lithub-serve")
                thread.start()
                deadline = _time.time() + 30.0
                while (thread.is_alive() and not getattr(server, "started", False)
                       and _time.time() < deadline):
                    _time.sleep(0.05)
                if not getattr(server, "started", False):
                    try:
                        server.should_exit = True
                    except Exception:
                        pass
                    thread.join(timeout=5)
                    message = outcome.get("error") or (
                        "uvicorn failed to start (port may be in use; see stderr)")
                    _emit_json({
                        "ok": False, "command": "serve", "status": "failed",
                        "error": {"code": "SERVE_START_FAILED",
                                  "message": message,
                                  "details": {"host": host, "port": port}}},
                        stream=real_stdout)
                    return EXIT_FAIL
                _emit_json({"ok": True, "command": "serve", "status": "running",
                            "base": base, "api": f"{base}/api/v1",
                            "data_root": str(root), "boot_id": ctx.boot_id,
                            "pid": os.getpid()}, stream=real_stdout)
                try:
                    while thread.is_alive():
                        thread.join(timeout=0.5)
                except KeyboardInterrupt:
                    server.should_exit = True
                    thread.join(timeout=10)
                if outcome.get("error"):
                    return EXIT_FAIL
                exit_code = outcome.get("exit")
                return EXIT_OK if exit_code in (None, 0) else EXIT_FAIL
            finally:
                sys.stdout = real_stdout
        print(f"=== LiteratureHub serve ===")
        print(f"data folder : {root}")
        print(f"api         : {base}/api/v1")
        print(f"proxy pac   : {base}/proxy.pac")
        print("stop        : Ctrl+C")
        try:
            uvicorn.run(app, host=host, port=port, log_level=lvl,
                        log_config=uvicorn_log_config(lvl))
        except KeyboardInterrupt:
            return EXIT_OK
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            return EXIT_OK if code == 0 else EXIT_FAIL
        return EXIT_OK
    finally:
        ctx.close()


def _cmd_search(ns) -> int:
    from .core import bootstrap as core_bootstrap
    from .services import papers as papers_service
    root = _root(ns)
    ctx = core_bootstrap.bootstrap(root, mode="read", command="search",
                                   require_db=True, activate=False)
    try:
        rows = papers_service.search(
            ctx.db, query=ns.query or "", year=ns.year, has_pdf=ns.has_pdf,
            has_md=ns.has_md, tag=ns.tag or "", sort=ns.sort, mode=ns.mode,
            group_id=ns.group, kind=ns.kind)
        total = len(rows)
        limit = max(0, int(ns.limit))
        rows = rows[:limit] if limit else rows
        out = {"ok": True, "command": "search", "query": ns.query or "",
               "mode": ns.mode, "total": total, "papers": rows}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"total {total} (showing {len(rows)})")
            for r in rows:
                print(f"  #{r['id']:>6}  {r.get('year') or '----'}  "
                      f"[{r.get('pdf_status','?')}/{r.get('md_status','?')}]  "
                      f"{r.get('title') or r.get('folder','')}")
        return EXIT_OK
    finally:
        ctx.close()


def _cmd_paper(ns) -> int:
    from .core import bootstrap as core_bootstrap
    from .services import papers as papers_service
    root = _root(ns)
    ctx = core_bootstrap.bootstrap(root, mode="read", command="paper",
                                   activate=False)
    try:
        if ctx.db is None:
            return _err(ns, "DB_NOT_FOUND", f"database not found: {ctx.db_path}",
                        EXIT_NOT_FOUND)
        try:
            detail = papers_service.get_paper(ctx.cfg, ctx.db, int(ns.paper_id))
        except papers_service.PaperNotFound as e:
            return _err(ns, "NOT_FOUND", str(e), EXIT_NOT_FOUND)
        if _json(ns):
            _emit_json({"ok": True, "command": "paper", **detail})
        else:
            print(f"#{detail['id']}  {detail.get('title') or '(no title)'}")
            for k in ("year", "journal", "volume", "issue", "pages", "doi",
                      "kind", "pdf_status", "md_status"):
                print(f"  {k:10}: {detail.get(k)}")
            print(f"  authors   : {'; '.join(detail.get('authors') or [])}")
            print(f"  tags      : {', '.join(detail.get('tags') or [])}")
            print(f"  files     : " + ", ".join(
                f"{f.get('kind')}:{f.get('rel_path') or f.get('name') or ''}"
                for f in (detail.get("files") or [])))
        return EXIT_OK
    finally:
        ctx.close()


def _report_md_from_dict(d: dict) -> str:
    lines = ["# LiteratureHub import report", "",
             f"- scanned root: `{d.get('root', '')}`",
             f"- scanned at (UTC): {d.get('scanned_at', '')}",
             f"- papers: {len(d.get('papers') or [])}  "
             f"errors: {len(d.get('errors') or [])}", ""]
    for p in d.get("papers") or []:
        lines.append(f"- `{p.get('folder', '')}` created={p.get('created')} "
                     f"files={p.get('files_seen', 0)}")
    if d.get("errors"):
        lines += ["", "## Errors", ""] + [f"- {e}" for e in d["errors"]]
    return "\n".join(lines) + "\n"


def _cmd_import(ns) -> int:
    from .core import bootstrap as core_bootstrap
    from .core.lock import LockError
    from .importer import report_json_path, report_markdown
    from .services import importing as importing_service
    src = Path(ns.root)
    if not src.exists() or not src.is_dir():
        return _err(ns, "NOT_FOUND", f"not a directory: {ns.root}", EXIT_NOT_FOUND)
    src = Path(os.path.abspath(str(src)))
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    dry = _dry(ns)
    if dry:
        from . import scanner
        groups, pdfs, stats = scanner.walk_candidates(src)
        plans = scanner.link(pdfs, groups)
        out = {
            "ok": True, "command": "import", "dry_run": True,
            "root": str(src),
            "scan_stats": {**stats, "groups": len(groups),
                           "pdf_candidates": len(pdfs), "plans": len(plans),
                           "linked": sum(1 for p in plans if p.pdf and p.group)},
            "plans": [{"key": p.key,
                       "pdf": str(p.pdf.path) if p.pdf else None,
                       "md": str(p.group.full_md) if p.group and p.group.full_md else None,
                       "match": p.match} for p in plans],
        }
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[dry-run] root={src} plans={len(plans)} "
                  f"groups={len(groups)} pdf_candidates={len(pdfs)}")
            for p in out["plans"]:
                print(f"  {p['key']}  pdf={p['pdf'] or '-'}")
        return EXIT_OK

    report_dict: dict | None = None
    report_md_text: str | None = None
    if _service_alive(cfg):
        token = _service_token(root, "cli_owner")
        status, body = _http("POST", _base_url(cfg) + "/api/v1/import", token,
                             {"root": str(src), "enrich": not ns.no_enrich},
                             timeout=1800)
        if status != 200:
            return _http_failure(ns, status, body)
        if not isinstance(body, dict):
            return _err(ns, "BAD_RESPONSE", "service returned a non-object import report",
                        EXIT_FAIL)
        report_dict = body
    else:
        _require_lock_free(ns, root)
        try:
            ctx = core_bootstrap.bootstrap(root, mode="write", command="import",
                                           allow_real_data=True)
        except LockError as e:
            return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK)
        try:
            report = importing_service.import_folder(
                ctx.cfg, ctx.db, str(src), not ns.no_enrich)
            report_dict = json.loads(report_json_path(report))
            report_md_text = report_markdown(report)
        finally:
            ctx.close()

    if ns.report_json:
        p = Path(ns.report_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report_dict, ensure_ascii=False, indent=2,
                                default=str), encoding="utf-8")
    if ns.report_md:
        p = Path(ns.report_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(report_md_text if report_md_text is not None
                     else _report_md_from_dict(report_dict), encoding="utf-8")
    errors = report_dict.get("errors") or []
    papers = report_dict.get("papers") or []
    out = {"ok": not errors, "command": "import", "root": str(src),
           "papers_count": len(papers), "errors_count": len(errors),
           "report": report_dict}
    if _json(ns):
        _emit_json(out)
    else:
        print(f"papers={len(papers)} errors={len(errors)}")
        for e in errors:
            print(f"[ERROR] {e}", file=sys.stderr)
    return EXIT_OK if not errors else EXIT_FAIL


def _cmd_backup(ns) -> int:
    from .services.maintenance import MaintenanceService
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    svc = MaintenanceService(root, cfg)
    res = svc.backup(backup_dir=ns.backup_dir, label=ns.label,
                     include_assets=not ns.no_assets,
                     allow_real_data=bool(getattr(ns, "allow_real_data", False)),
                     validate_only=_dry(ns))
    if _json(ns):
        return _emit_result(ns, res, "backup")
    if res.get("ok"):
        print(f"backup {res.get('status')}: {res.get('backup_dir')}")
        return EXIT_OK
    return _emit_result(ns, res, "backup")


def _cmd_verify(ns) -> int:
    from .services.maintenance import MaintenanceService
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    svc = MaintenanceService(root, cfg)
    mode = "quick" if ns.quick else "full"
    allow = bool(getattr(ns, "allow_real_data", False))
    if ns.backup_dir:
        res = svc.verify_backup(ns.backup_dir, mode=mode,
                                allow_real_data=allow)
        command = "verify_backup"
    else:
        res = svc.verify_library(
            mode=mode, include_unreferenced=bool(ns.include_unreferenced),
            allow_real_data=allow)
        command = "verify"
    if _json(ns):
        return _emit_result(ns, res, command)
    if res.get("ok"):
        print(f"{command} ok")
        return EXIT_OK
    return _emit_result(ns, res, command)


def _cmd_restore(ns) -> int:
    from .core.lock import LockError, acquire_write_lease
    from .services.maintenance import MaintenanceService
    from . import __version__
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    backup_dir = Path(ns.backup_dir)
    if not backup_dir.exists():
        return _err(ns, "NOT_FOUND", f"backup directory not found: {backup_dir}",
                    EXIT_NOT_FOUND)
    target_db = Path(ns.target_db) if ns.target_db else cfg.db_path()
    if not target_db.is_absolute():
        target_db = root / target_db
    svc = MaintenanceService(root, cfg)
    allow = bool(getattr(ns, "allow_real_data", False))
    if _dry(ns):
        res = svc.restore(backup_dir, target_db=target_db, mode=ns.mode,
                          dry_run=True, allow_real_data=allow,
                          backup_parent=ns.backup_parent)
        if _json(ns):
            return _emit_result(ns, res, "restore", extra={"dry_run": True})
        if res.get("ok"):
            print(f"restore dry_run: {res.get('status')}")
            return EXIT_OK
        return _emit_result(ns, res, "restore", extra={"dry_run": True})

    # Refuse protected-real / invalid backups BEFORE taking the write lock:
    # a refused restore must never create or modify data/.lithub.lock.
    guard = _apply_target_guard(ns, target_db, "restore",
                                allow_real_data=allow,
                                require_exists=False)
    if guard is not None:
        return guard
    pre = svc.restore(backup_dir, target_db=target_db, mode=ns.mode,
                      dry_run=True, allow_real_data=allow,
                      backup_parent=ns.backup_parent)
    if not pre.get("ok"):
        return _emit_result(ns, pre, "restore")

    try:
        _require_lock_free(ns, root)
        lease = acquire_write_lease(root, target_db, app_version=__version__)
    except CliError:
        raise
    except LockError as e:
        return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK)
    try:
        res = svc.restore(backup_dir, target_db=target_db, mode=ns.mode,
                          dry_run=False, allow_real_data=allow,
                          backup_parent=ns.backup_parent)
    finally:
        lease.release()
    if _json(ns):
        return _emit_result(ns, res, "restore")
    if res.get("ok"):
        print(f"restore {res.get('status')}: {res.get('target_db')}")
        return EXIT_OK
    return _emit_result(ns, res, "restore")


def _cmd_repair(ns) -> int:
    from . import __version__
    from .core.lock import LockError, acquire_write_lease
    from .services.maintenance import MaintenanceService
    if ns.apply and _dry(ns):
        raise CliError("USAGE", "--apply 与 --dry-run 不能同时使用", EXIT_USAGE)
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    svc = MaintenanceService(root, cfg)
    allow = bool(getattr(ns, "allow_real_data", False))
    db_path = cfg.db_path()
    if not ns.apply:
        res = svc.repair(apply=False, allow_real_data=allow,
                         db_path=db_path)
        if _json(ns):
            return _emit_result(ns, res, "repair")
        if res.get("ok"):
            print("repair preview (dry-run): use --apply to repair")
            return EXIT_OK
        return _emit_result(ns, res, "repair")

    guard = _apply_target_guard(ns, db_path, "repair",
                                allow_real_data=allow)
    if guard is not None:
        return guard
    try:
        _require_lock_free(ns, root)
        lease = acquire_write_lease(root, db_path, app_version=__version__)
    except CliError:
        raise
    except LockError as e:
        return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK)
    try:
        res = svc.repair(apply=True, allow_real_data=allow,
                         backup_dir=ns.backup_dir, db_path=db_path,
                         lease=lease)
    finally:
        lease.release()
    if _json(ns):
        return _emit_result(ns, res, "repair")
    if res.get("ok"):
        print(f"repair {res.get('status')}: {res.get('fixed')}")
        return EXIT_OK
    return _emit_result(ns, res, "repair")


def _cmd_library_check(ns) -> int:
    from .services.quality import inspect_library
    from .services.portable import export_portable
    command = "portable" if hasattr(ns, "target") else "quality"
    ctx = _read_only_ctx(ns, command)
    try:
        if ctx.db is None or not ctx.db.is_v2:
            return _err(ns, "NOT_V2", "请指定已存在的 v2 库", EXIT_REFUSED)
        if command == "quality":
            result = inspect_library(ctx.db, ctx.cfg, deep=not ns.quick)
        else:
            apply = ns.apply and not _dry(ns)
            if not Path(ns.target).is_absolute() or (apply and not ns.plan_id):
                return _err(ns, "USAGE", "需提供绝对目标路径，提交时需要 --plan-id", EXIT_USAGE)
            result = export_portable(ctx.db, ns.target, cfg=ctx.cfg, root=_root(ns),
                                     dry_run=not apply, plan_id=ns.plan_id)
    finally:
        ctx.close()
    if not _json(ns):
        print(json.dumps(result.get("counts", result), ensure_ascii=False, indent=2))
    return _emit_result(ns, result, command)


def _cmd_links(ns) -> int:
    from .services.external_links import external_assets, relocate_external_assets

    relocate = ns.action == "relocate"
    apply = ns.apply and not _dry(ns)
    if not relocate and any((ns.apply, ns.old_root, ns.new_root, ns.verified_only, ns.plan_id)):
        return _err(ns, "USAGE", "目录和写入选项只用于 links relocate", EXIT_USAGE)
    if relocate and (not ns.old_root or not ns.new_root or (apply and not ns.plan_id)):
        return _err(ns, "USAGE", "请提供 --old-root 和 --new-root，写入还需 --plan-id", EXIT_USAGE)

    root = _root(ns)
    payload = dict(asset_ids=ns.asset_ids, verified_only=ns.verified_only, plan_id=ns.plan_id,
                   old_root=ns.old_root, new_root=ns.new_root, dry_run=not apply)
    if apply and _service_alive(cfg := _read_cfg(ns, root)):
        status, result = _http("POST", _base_url(cfg) + "/api/v1/library/relocate",
                               _service_token(root), payload, timeout=3600)
        if status != 200:
            return _http_failure(ns, status, result)
    else:
        if apply:
            with_read = _read_only_ctx(ns, "links")
            try:
                if with_read.db is None or not with_read.db.is_v2:
                    return _err(ns, "NOT_V2", "请指定已存在的 v2 库", EXIT_REFUSED)
            finally:
                with_read.close()
        ctx = _write_ctx(ns, "links") if apply else _read_only_ctx(ns, "links")
        try:
            if ctx.db is None or not ctx.db.is_v2:
                return _err(ns, "NOT_V2", "请指定已存在的 v2 库", EXIT_REFUSED)
            try:
                if relocate:
                    result = relocate_external_assets(ctx.db, cfg=ctx.cfg, root=root, **payload)
                else:
                    result = external_assets(ctx.db, cfg=ctx.cfg, root=root,
                                             probe=ns.action == "check", asset_ids=ns.asset_ids)
            except ValueError as exc:
                return _err(ns, "INVALID_SELECTION", str(exc), EXIT_USAGE)
        finally:
            ctx.close()
    if not _json(ns):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return _emit_result(ns, result, "links", extra={"action": ns.action})


def _cmd_recover_copy(ns) -> int:
    from .migrations.recovery import recover_copy
    accepted = {}
    for item in ns.accept_file:
        key, sep, value = item.partition("=")
        if not sep or not key.isdecimal() or key in accepted or len(value) != 64:
            return _err(ns, "USAGE", "每个 --accept-file 应为不同的文件编号=SHA256", EXIT_USAGE)
        accepted[key] = value.lower()
    result = recover_copy(_root(ns), ns.target, original_root=ns.original_root,
                          plan_id=ns.plan_id, accept=accepted, apply=ns.apply and not _dry(ns))
    if result.get("ok") and not _json(ns):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return _emit_result(ns, result, "recover-copy")


def _cmd_migrate(ns) -> int:
    from . import __version__
    from .core.lock import LockError, acquire_write_lease
    from .migrations import check_migration, migrate_database
    if ns.check and ns.apply:
        raise CliError("USAGE", "--check 与 --apply 只能选一个", EXIT_USAGE)
    if not ns.check and not ns.apply:
        raise CliError("USAGE", "migrate 需要 --check 或 --apply", EXIT_USAGE)
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    db_path = cfg.db_path()
    allow = bool(getattr(ns, "allow_real_data", False))
    do_apply = bool(ns.apply) and not _dry(ns)

    if not do_apply:
        res = check_migration(db_path, root=root, allow_real_data=allow)
        res["command"] = "migrate"
        res["mode"] = "check"
        status = res.get("status")
        msg = ""
        if status == "already_migrated":
            ec, code = EXIT_OK, ""
        elif status == "needs_migration":
            ec, code = EXIT_FAIL, "MIGRATION_REQUIRED"
            msg = (f"migrate check: needs_migration (schema "
                   f"{res.get('schema_version')})")
        elif status == "refused":
            ec, code = EXIT_REFUSED, "REAL_LIBRARY_REFUSED"
            msg = "; ".join(str(e) for e in (res.get("errors") or [])) or "refused"
        elif status == "not_found":
            ec, code = EXIT_NOT_FOUND, "DB_NOT_FOUND"
            msg = "; ".join(str(e) for e in (res.get("errors") or [])) or "database not found"
        elif status == "failed":
            ec, code = EXIT_FAIL, "MIGRATION_CHECK_FAILED"
            msg = "; ".join(str(e) for e in (res.get("errors") or [])) or "migrate check failed"
        else:
            ec, code = EXIT_FAIL, "MIGRATION_CHECK_FAILED"
            msg = f"migrate check: {status}"
        if _json(ns):
            out = dict(res)
            if ec != EXIT_OK:
                out["ok"] = False
                out["error"] = {"code": code, "message": msg, "details": res}
            _emit_json(out)
        else:
            print(f"migrate check: {status} "
                  f"(schema {res.get('schema_version')})")
            for e in res.get("errors") or []:
                print(f"[ERROR] {e}", file=sys.stderr)
            if msg and not res.get("errors"):
                print(f"[ERROR] {msg}", file=sys.stderr)
        return ec

    guard = _apply_target_guard(ns, db_path, "migrate",
                                allow_real_data=allow)
    if guard is not None:
        return guard
    try:
        _require_lock_free(ns, root)
        lease = acquire_write_lease(root, db_path, app_version=__version__)
    except CliError:
        raise
    except LockError as e:
        return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK)
    try:
        res = migrate_database(db_path, root=root, backup_dir=ns.backup_dir,
                               allow_real_data=allow)
    finally:
        lease.release()
    res["command"] = "migrate"
    res["mode"] = "apply"
    if _json(ns):
        out = {"command": "migrate", "mode": "apply", **res}
        if not res.get("ok"):
            ec, code, message, details = _classify_result(res)
            if res.get("status") == "refused":
                code, ec = "REAL_LIBRARY_REFUSED", EXIT_REFUSED
            out["error"] = {"code": code, "message": message,
                            "details": details}
            _emit_json(out)
            return ec
        _emit_json(out)
        return EXIT_OK
    if res.get("ok"):
        print(f"migrate: {res.get('status')}")
        return EXIT_OK
    res_msg = "; ".join(str(e) for e in (res.get("errors") or [])) or "migration failed"
    if res.get("status") == "refused":
        return _err(ns, "REAL_LIBRARY_REFUSED", res_msg, EXIT_REFUSED)
    return _err(ns, "MIGRATION_FAILED", res_msg, EXIT_FAIL, {"report": res})


def _cmd_unlock(ns) -> int:
    from .core.lock import describe_holder, probe_lock, unlock_force
    root = _root(ns)
    if _dry(ns):
        # --dry-run is preview-only: never clear/truncate the lock file.
        probe = probe_lock(root)
        if ns.force:
            would = bool(probe.get("exists") and probe.get("held") is False)
            out = {"ok": True, "command": "unlock", "force": True,
                   "dry_run": True, "status": "dry_run",
                   "would_release": would, **probe}
            if _json(ns):
                _emit_json(out)
            else:
                print(f"[dry-run] unlock --force would "
                      f"{'clear stale lock JSON' if would else 'not release (no stale lock / lock held)'}")
        else:
            out = {"ok": True, "command": "unlock", "force": False,
                   "dry_run": True, "status": "dry_run", **probe}
            if _json(ns):
                _emit_json(out)
            else:
                print("[dry-run] " + (
                    "lock: none" if not probe.get("exists") else
                    "lock: held by live process: " + describe_holder(probe.get("holder"))
                    if probe.get("held") is True else
                    "lock: stale/corrupt JSON (OS lock is free)" if
                    (probe.get("stale") or probe.get("corrupt")) else "lock: free"))
        return EXIT_OK
    if not ns.force:
        probe = probe_lock(root)
        out = {"ok": True, "command": "unlock", "force": False, **probe}
        if _json(ns):
            _emit_json(out)
        else:
            if not probe.get("exists"):
                print("lock: none")
            elif probe.get("held") is True:
                print("lock: held by live process: "
                      + describe_holder(probe.get("holder")))
            elif probe.get("stale") or probe.get("corrupt"):
                print("lock: stale/corrupt JSON (OS lock is free); "
                      "run `lithub unlock --force` to clear")
            else:
                print("lock: free")
        return EXIT_OK
    res = unlock_force(root)
    out = {"command": "unlock", "force": True, **res}
    if res.get("status") == "held" or not res.get("ok"):
        ec, code, message, details = _classify_result(res)
        if res.get("status") == "held":
            ec, code = EXIT_LOCK, "LOCK_HELD"
        elif ec == EXIT_OK:
            ec, code = EXIT_FAIL, "UNLOCK_FAILED"
            message = res.get("message") or "unlock failed"
        out["ok"] = False
        out["error"] = {"code": code, "message": message, "details": details}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"unlock: {res.get('status')} - {res.get('message')}",
                  file=sys.stderr)
        return ec
    if _json(ns):
        _emit_json(out)
    else:
        print(f"unlock: {res.get('status')} - {res.get('message')}")
    return EXIT_OK


def _print_clients_human(rows_or_row, action: str) -> None:
    if isinstance(rows_or_row, list):
        for c in rows_or_row:
            rev = " (revoked)" if c.get("revoked_at") else ""
            print(f"{c.get('client_id')}  [{c.get('credential_type')}]{rev}  "
                  f"{c.get('name')}  scopes={','.join(c.get('scopes') or [])}")
    elif isinstance(rows_or_row, dict):
        d = rows_or_row
        if action in ("create", "rotate"):
            print(f"client_id: {d.get('client_id')}")
            print(f"name: {d.get('name')}")
            print(f"credential_type: {d.get('credential_type')}")
            print(f"scopes: {','.join(d.get('scopes') or [])}")
            print(f"token: {d.get('token')}")
            print("(token 只显示这一次；请立即保存)")
        else:
            print(f"client_id: {d.get('client_id')}  revoked_at: {d.get('revoked_at')}")


def _parse_scopes_arg(raw) -> list[str] | None:
    if raw is None:
        return None
    out: list[str] = []
    for item in raw:
        for part in str(item).replace(",", " ").split():
            if part.strip():
                out.append(part.strip())
    return out


def _cmd_client(ns) -> int:
    from .auth import clients as clients_mod
    from .auth import owner as owner_mod
    from .auth import scopes as scopes_mod
    sub = getattr(ns, "client_cmd", None)
    if not sub:
        raise CliError("USAGE", "client 需要子命令: list|create|revoke|rotate|recover-owner",
                       EXIT_USAGE)
    if sub == "create":
        _sc = _parse_scopes_arg(ns.scopes)
        if _sc is not None:
            try:
                scopes_mod.normalize_scopes(_sc)
            except ValueError as e:
                return _err(ns, "INVALID_SCOPES", str(e), EXIT_USAGE)
    root = _root(ns)
    if sub == "list":
        # Listing is read-only: zero writes (no lock file, no DB schema/owner
        # initialization, no secrets file), even with --dry-run or a fresh root.
        from .core import bootstrap as core_bootstrap
        from .core.bootstrap import BootstrapError
        cfg = _read_cfg(ns, root)
        alive = _service_alive(cfg)
        rows = None
        if alive:
            token = _service_token(root, "cli_owner")
            base = _base_url(cfg)
            status, body = _http("GET", base + "/api/v1/clients", token)
            if status != 200:
                return _http_failure(ns, status, body)
            rows = (body or {}).get("clients") if isinstance(body, dict) else body
        else:
            try:
                rctx = core_bootstrap.bootstrap(
                    root, mode="read", command="client-list", activate=False)
            except BootstrapError as e:
                return _err(ns, e.code, str(e),
                            EXIT_NOT_FOUND if e.code == "DB_NOT_FOUND" else EXIT_FAIL)
            try:
                if rctx.db is None:
                    return _err(ns, "NOT_FOUND",
                                f"database not found: {rctx.db_path}",
                                EXIT_NOT_FOUND)
                try:
                    rows = clients_mod.list_clients(rctx.db)
                except clients_mod.ClientError as e:
                    ec = (EXIT_REFUSED if getattr(e, "status_code", 422) == 409
                          else EXIT_USAGE if getattr(e, "status_code", 422) == 422
                          else EXIT_FAIL)
                    return _err(ns, e.code, str(e), ec)
            finally:
                rctx.close()
        out = {"ok": True, "command": "client", "action": "list",
               "clients": rows or [], "count": len(rows or [])}
        if _dry(ns):
            out["dry_run"] = True
        if _json(ns):
            _emit_json(out)
        else:
            _print_clients_human(rows or [], "list")
        return EXIT_OK
    if _dry(ns) and sub in ("create", "revoke", "rotate"):
        # dry-run: validate inputs / lookup read-only, write nothing
        if sub == "create":
            name = (ns.name or "").strip() if isinstance(ns.name, str) else ""
            if not name or len(name) > 120:
                return _err(ns, "USAGE", "name must be 1..120 characters", EXIT_USAGE)
            scopes = _parse_scopes_arg(ns.scopes) or ["read"]
            try:
                scopes = scopes_mod.normalize_scopes(scopes)
            except ValueError as e:
                return _err(ns, "INVALID_SCOPES", str(e), EXIT_USAGE)
            out = {"ok": True, "command": "client", "action": "create",
                   "dry_run": True, "would_create": {"name": name, "scopes": scopes}}
            if _json(ns):
                _emit_json(out)
            else:
                print(f"[dry-run] would create client {name!r} scopes={scopes}")
            return EXIT_OK
        from .core import bootstrap as core_bootstrap
        from .core.bootstrap import BootstrapError
        try:
            rctx = core_bootstrap.bootstrap(
                root, mode="read", command=f"client-{sub}-dry", activate=False)
        except BootstrapError as e:
            return _err(ns, e.code, str(e), EXIT_FAIL)
        try:
            if rctx.db is None:
                return _err(ns, "NOT_FOUND", f"database not found: {rctx.db_path}",
                            EXIT_NOT_FOUND)
            try:
                row = clients_mod.find_by_client_id(rctx.db, ns.client_id)
            except Exception as e:
                return _err(ns, "SCHEMA_UNAVAILABLE",
                            f"cannot read api_clients: {type(e).__name__}: {e}",
                            EXIT_FAIL)
            if not row:
                return _err(ns, "NOT_FOUND", f"client {ns.client_id} not found",
                            EXIT_NOT_FOUND)
            if row["credential_type"] != "external_client":
                return _err(ns, "owner_credential",
                            "owner credentials cannot be rotated/revoked here; "
                            "use `client recover-owner`", EXIT_REFUSED)
            if sub == "rotate" and row.get("revoked_at"):
                return _err(ns, "client_revoked",
                            "cannot rotate a revoked client", EXIT_REFUSED)
            out = {"ok": True, "command": "client", "action": sub,
                   "dry_run": True, "client_id": ns.client_id,
                   "would": "revoke" if sub == "revoke" else "rotate"}
            if _json(ns):
                _emit_json(out)
            else:
                print(f"[dry-run] would {out['would']} client {ns.client_id}")
            return EXIT_OK
        finally:
            rctx.close()

    if sub == "recover-owner":
        cfg = _read_cfg(ns, root)
        alive = _service_alive(cfg)
        if _dry(ns):
            from .core.lock import describe_holder, probe_lock
            probe = probe_lock(root)
            tty = bool(getattr(sys.stdin, "isatty", lambda: False)()
                       and getattr(sys.stdout, "isatty", lambda: False)())
            reason = ""
            msg = ""
            if alive:
                reason, msg = "service_running", "服务仍在运行；请先停止服务"
            elif probe.get("exists") and probe.get("held") is not False:
                reason = "lock_held" if probe.get("held") else "lock_unknown"
                msg = "写锁被活进程持有: " + describe_holder(probe.get("holder"))
            elif not tty:
                reason, msg = "not_a_tty", "recover-owner 需要真实交互终端(TTY)"
            if reason:
                out = {"ok": False, "command": "client", "action": sub,
                       "dry_run": True, "reason": reason, "message": msg,
                       "error": {"code": reason.upper(), "message": msg,
                                 "details": {"reason": reason}}}
                if _json(ns):
                    _emit_json(out)
                else:
                    print(f"[ERROR] {msg}", file=sys.stderr)
                return (EXIT_REFUSED if reason in
                        ("service_running", "lock_held", "lock_unknown", "not_a_tty")
                        else EXIT_FAIL)
            out = {"ok": True, "command": "client", "action": sub,
                   "dry_run": True, "would": "recover owner credentials"}
            if _json(ns):
                _emit_json(out)
            else:
                print("[dry-run] would recover owner credentials")
            return EXIT_OK
        if _json(ns):
            def _out(s):
                print(s, file=sys.stderr, flush=True)

            def _in(prompt):
                sys.stderr.write(prompt)
                sys.stderr.flush()
                line = sys.stdin.readline()
                return line.rstrip("\r\n") if line else ""
            res = owner_mod.recover_owner(
                root, db_path=cfg.db_path(), app_version=__import__("lithub").__version__,
                service_alive=alive, output_fn=_out, input_fn=_in)
        else:
            res = owner_mod.recover_owner(
                root, db_path=cfg.db_path(), app_version=__import__("lithub").__version__,
                service_alive=alive)
        out = {"command": "client", "action": sub, **res}
        if res.get("ok"):
            if _json(ns):
                _emit_json(out)
            else:
                print(f"recover-owner: {res.get('status')} "
                      f"(client_ids={res.get('client_ids')})")
            return EXIT_OK
        reason = str(res.get("reason") or "failed")
        ec = (EXIT_NOT_FOUND if reason == "db_missing" else
              EXIT_REFUSED if reason in ("service_running", "lock_held",
                                         "lock_unknown", "not_a_tty",
                                         "not_confirmed", "schema_missing")
              else EXIT_FAIL)
        code = reason.upper()
        msg = res.get("message") or f"recover-owner refused ({reason})"
        if _json(ns):
            out["error"] = {"code": code, "message": msg,
                            "details": {"reason": reason}}
            _emit_json(out)
        else:
            print(f"[ERROR] recover-owner refused: {msg}", file=sys.stderr)
        return ec

    cfg = _read_cfg(ns, root)
    alive = _service_alive(cfg)
    if alive:
        token = _service_token(root, "cli_owner")
        base = _base_url(cfg)
        if sub == "create":
            scopes = _parse_scopes_arg(ns.scopes)
            try:
                if scopes:
                    scopes_mod.normalize_scopes(scopes)
            except ValueError as e:
                raise CliError("INVALID_SCOPES", str(e), EXIT_USAGE)
            status, body = _http("POST", base + "/api/v1/clients", token,
                                 {"name": ns.name, "scopes": scopes})
            if status != 200:
                return _http_failure(ns, status, body)
            if _json(ns):
                _emit_json({"ok": True, "command": "client", "action": "create",
                            **body})
            else:
                _print_clients_human(body, "create")
            return EXIT_OK
        if sub in ("revoke", "rotate"):
            status, body = _http("POST", base + f"/api/v1/clients/{ns.client_id}/{sub}",
                                 token, {})
            if status != 200:
                return _http_failure(ns, status, body)
            if _json(ns):
                _emit_json({"ok": True, "command": "client", "action": sub,
                            **body})
            else:
                _print_clients_human(body, sub)
            return EXIT_OK

    # offline (service not running): lock must be free; use bootstrap write
    try:
        _require_lock_free(ns, root)
    except CliError:
        raise
    from .core import bootstrap as core_bootstrap
    from .core.lock import LockError
    try:
        ctx = core_bootstrap.bootstrap(
            root, mode="write", command=f"client-{sub}",
            allow_real_data=bool(getattr(ns, "allow_real_data", False)))
    except LockError as e:
        return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK)
    try:
        db = ctx.db
        try:
            if sub == "create":
                scopes = _parse_scopes_arg(ns.scopes)
                row = clients_mod.create_client(db, name=ns.name, scopes=scopes)
                if _json(ns):
                    _emit_json({"ok": True, "command": "client",
                                "action": "create", **row})
                else:
                    _print_clients_human(row, "create")
                return EXIT_OK
            if sub == "revoke":
                row = clients_mod.revoke_client(db, ns.client_id)
                if _json(ns):
                    _emit_json({"ok": True, "command": "client",
                                "action": "revoke", **row})
                else:
                    _print_clients_human(row, "revoke")
                return EXIT_OK
            if sub == "rotate":
                row = clients_mod.rotate_client(db, ns.client_id)
                if _json(ns):
                    _emit_json({"ok": True, "command": "client",
                                "action": "rotate", **row})
                else:
                    _print_clients_human(row, "rotate")
                return EXIT_OK
        except KeyError:
            return _err(ns, "NOT_FOUND", f"client {ns.client_id} not found",
                        EXIT_NOT_FOUND)
        except clients_mod.ClientError as e:
            ec = (EXIT_NOT_FOUND if getattr(e, "status_code", 422) == 404 else
                  (EXIT_USAGE if getattr(e, "status_code", 422) == 422 else
                   EXIT_REFUSED))
            return _err(ns, e.code, str(e), ec)
    finally:
        ctx.close()
    raise CliError("USAGE", f"unknown client subcommand: {sub}", EXIT_USAGE)


# ------------------------------------------------ 2.0-b2 task/tool/acquire

def _task_error_exit(ns, e) -> int:
    code = getattr(e, "code", None) or "task_error"
    status = int(getattr(e, "status_code", 400) or 400)
    if status == 404:
        ec = EXIT_NOT_FOUND
    elif status == 403:
        ec = EXIT_REFUSED
    elif status == 409:
        ec = EXIT_REFUSED if code in (
            "TASK_INSPECTION_REQUIRED", "request_expired", "request_revoked",
            "request_rejected", "request_already_used") else EXIT_LOCK
    elif status == 422:
        ec = EXIT_USAGE
    elif status == 501:
        ec = EXIT_UNCONFIGURED
    elif status == 400 and code in ("batch_disabled", "batch_too_large"):
        ec = EXIT_REFUSED
    else:
        ec = EXIT_FAIL
    return _err(ns, code, str(e), ec, getattr(e, "details", None))


def _http_exception_failure(ns, e) -> int:
    status = int(getattr(e, "status_code", 500) or 500)
    detail = getattr(e, "detail", None)
    msg = detail if isinstance(detail, str) else json.dumps(
        detail, ensure_ascii=False, default=str)
    code = {404: "NOT_FOUND", 409: "CONFLICT", 422: "USAGE",
            501: "NOT_CONFIGURED"}.get(status, f"HTTP_{status}")
    if status == 409:
        ec = EXIT_LOCK
    elif status == 404:
        ec = EXIT_NOT_FOUND
    elif status == 422:
        ec = EXIT_USAGE
    elif status == 501:
        ec = EXIT_UNCONFIGURED
    elif status == 403:
        ec = EXIT_REFUSED
    else:
        ec = EXIT_FAIL
    return _err(ns, code, msg, ec, {"http_status": status})


def _read_only_ctx(ns, command: str):
    if _external_api.get() is not None:
        raise CliError("EXTERNAL_LOCAL_ACCESS_REFUSED",
                       "外部 API 模式下，此操作需要服务端接口", EXIT_REFUSED)
    from .core import bootstrap as core_bootstrap
    return core_bootstrap.bootstrap(_root(ns), mode="read", command=command,
                                    activate=False)


def _write_ctx(ns, command: str):
    if _external_api.get() is not None:
        raise CliError("EXTERNAL_LOCAL_ACCESS_REFUSED",
                       "外部 API 模式下，此操作需要服务端接口", EXIT_REFUSED)
    from .core import bootstrap as core_bootstrap
    from .core.lock import LockError
    root = _root(ns)
    _require_lock_free(ns, root)
    try:
        return core_bootstrap.bootstrap(
            root, mode="write", command=command,
            allow_real_data=bool(getattr(ns, "allow_real_data", False)))
    except LockError as e:
        holder = getattr(e, "holder", None)
        raise CliError("LOCK_HELD", str(e), EXIT_LOCK,
                       {"holder": holder, "lock_path": getattr(e, "lock_path", None)})


def _wait_task_local(db, task_id: int, timeout: float):
    import time as _t
    from .services import tasks as ts
    deadline = _t.time() + max(0.0, float(timeout))
    task = ts.get_task(db, int(task_id))
    while task["status"] not in ts.TERMINAL_STATUSES and _t.time() < deadline:
        _t.sleep(0.05)
        task = ts.get_task(db, int(task_id))
    return task, task["status"] not in ts.TERMINAL_STATUSES


def _wait_task_online(base: str, token: str, task_id: int, timeout: float):
    import time as _t
    from .services import tasks as ts
    deadline = _t.time() + max(0.0, float(timeout))
    status, body = _http("GET", f"{base}/api/v1/tasks/{int(task_id)}", token,
                         timeout=30)
    while status == 200 and isinstance(body, dict) and \
            body.get("status") not in ts.TERMINAL_STATUSES and \
            _t.time() < deadline:
        _t.sleep(0.2)
        status, body = _http("GET", f"{base}/api/v1/tasks/{int(task_id)}",
                             token, timeout=30)
    if status != 200 or not isinstance(body, dict):
        return None, False, status, body
    return body, body.get("status") not in ts.TERMINAL_STATUSES, status, body


def _task_retry_dry_summary(ns, orig: dict) -> dict:
    from .services import tasks as ts
    if orig["status"] in ts.ACTIVE_STATUSES:
        raise CliError("TASK_ACTIVE",
                       f"task {orig['id']} is still active ({orig['status']})",
                       EXIT_LOCK, {"status": orig["status"]})
    if orig.get("inspection_required") and not ns.inspection_acknowledged:
        raise CliError(
            "TASK_INSPECTION_REQUIRED",
            f"task {orig['id']} requires --inspection-acknowledged before retry",
            EXIT_REFUSED, {"task_id": orig["id"]})
    return {"ok": True, "command": "task", "action": "retry",
            "dry_run": True, "task_id": orig["id"],
            "source_status": orig["status"],
            "would": "create a retry task for failed/interrupted items",
            "inspection_acknowledged": bool(ns.inspection_acknowledged)}


def _cmd_task(ns) -> int:
    sub = getattr(ns, "task_cmd", None)
    if not sub:
        raise CliError("USAGE",
                       "task 需要子命令: list|show|events|cancel|retry|cleanup",
                       EXIT_USAGE)
    from .services import tasks as ts
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    alive = _service_alive(cfg)
    base = _base_url(cfg)
    out: dict | None = None
    if sub in ("list", "show", "events"):
        if alive:
            token = _service_token(root, "cli_owner")
            if sub == "list":
                params = {"status": ns.status or "",
                          "task_type": ns.task_type or "",
                          "paper_id": ns.paper_id, "limit": ns.limit,
                          "offset": ns.offset}
                q = urllib.parse.urlencode(
                    {k: v for k, v in params.items() if v not in (None, "")})
                status, body = _http("GET", base + "/api/v1/tasks" +
                                     (("?" + q) if q else ""), token)
            elif sub == "show":
                status, body = _http(
                    "GET", base + f"/api/v1/tasks/{int(ns.task_id)}", token)
            else:
                q = urllib.parse.urlencode({"after_id": int(ns.after_id),
                                            "limit": int(ns.limit)})
                status, body = _http(
                    "GET", base + f"/api/v1/tasks/{int(ns.task_id)}/events?{q}",
                    token)
            if status != 200:
                return _task_http_failure(ns, status, body)
            out = {"ok": True, "command": "task", "action": sub,
                   **(body if isinstance(body, dict) else {"data": body})}
        else:
            ctx = _read_only_ctx(ns, f"task-{sub}")
            try:
                if ctx.db is None:
                    return _err(ns, "DB_NOT_FOUND",
                                f"database not found: {ctx.db_path}",
                                EXIT_NOT_FOUND)
                try:
                    if sub == "list":
                        rows = ts.list_tasks(
                            ctx.db, status=ns.status, task_type=ns.task_type,
                            paper_id=ns.paper_id, limit=ns.limit,
                            offset=ns.offset)
                        out = {"ok": True, "command": "task", "action": "list",
                               "tasks": rows, "count": len(rows),
                               "limit": ns.limit, "offset": ns.offset}
                    elif sub == "show":
                        task = ts.get_task(ctx.db, int(ns.task_id),
                                           include_items=True)
                        out = {"ok": True, "command": "task", "action": "show",
                               **task}
                    else:
                        ev = ts.list_events(ctx.db, int(ns.task_id),
                                            after_id=int(ns.after_id),
                                            limit=int(ns.limit))
                        out = {"ok": True, "command": "task", "action": "events",
                               "task_id": int(ns.task_id), "events": ev,
                               "count": len(ev)}
                except ts.TaskNotFound as e:
                    return _task_error_exit(ns, e)
                except ts.TaskError as e:
                    return _task_error_exit(ns, e)
            finally:
                ctx.close()
        if _json(ns):
            _emit_json(out)
        elif sub == "list":
            print(f"tasks: {out.get('count', 0)}")
            for t in out.get("tasks") or []:
                print(f"  #{t.get('id')}  [{t.get('task_type')}] "
                      f"{t.get('status')}  {t.get('created_at')}")
        elif sub == "show":
            print(f"task #{out.get('id')}  {out.get('task_type')}  "
                  f"{out.get('status')}")
            for it in out.get("items") or []:
                print(f"  item {it.get('id')} {it.get('item_key')} "
                      f"{it.get('status')} {it.get('outcome')}")
        else:
            for e in out.get("events") or []:
                print(f"  #{e.get('id')} {e.get('ts')} {e.get('event_type')} "
                      f"{e.get('message')}")
        return EXIT_OK

    if _dry(ns):
        ctx = _read_only_ctx(ns, f"task-{sub}-dry")
        try:
            if ctx.db is None:
                return _err(ns, "DB_NOT_FOUND",
                            f"database not found: {ctx.db_path}",
                            EXIT_NOT_FOUND)
            try:
                orig = ts.get_task(ctx.db, int(ns.task_id))
            except ts.TaskNotFound as e:
                return _task_error_exit(ns, e)
            try:
                if sub == "cancel":
                    if orig["status"] in ts.TERMINAL_STATUSES:
                        return _err(ns, "TASK_NOT_ACTIVE",
                                    f"task {ns.task_id} is already {orig['status']}",
                                    EXIT_LOCK, {"status": orig["status"]})
                    out = {"ok": True, "command": "task", "action": "cancel",
                           "dry_run": True, "task_id": orig["id"],
                           "status": orig["status"],
                           "would": f"request cancel of task {orig['id']}"}
                elif sub == "retry":
                    out = _task_retry_dry_summary(ns, orig)
                else:
                    if orig["status"] in ts.ACTIVE_STATUSES:
                        return _err(ns, "TASK_ACTIVE",
                                    f"task {orig['id']} is still active "
                                    f"({orig['status']})", EXIT_LOCK,
                                    {"status": orig["status"]})
                    if orig.get("inspection_required") and not ns.force:
                        return _err(ns, "TASK_INSPECTION_REQUIRED",
                                    f"task {orig['id']} requires --force to clean "
                                    "temporary files (manifest is kept)",
                                    EXIT_REFUSED, {"task_id": orig["id"]})
                    out = {"ok": True, "command": "task", "action": "cleanup",
                           "dry_run": True, "task_id": orig["id"],
                           "would": "clean up task temp artifacts (manifest kept)"}
            except CliError as e:
                return _err(ns, e.code, e.message, e.exit_code, e.details)
        finally:
            ctx.close()
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[dry-run] {out.get('would')}")
        return EXIT_OK

    if sub == "cancel":
        if alive:
            token = _service_token(root, "cli_owner")
            status, body = _http(
                "POST", base + f"/api/v1/tasks/{int(ns.task_id)}/cancel",
                token, {})
            if status != 200:
                return _task_http_failure(ns, status, body)
            out = {"ok": True, "command": "task", "action": "cancel",
                   **(body or {})}
        else:
            ctx = _write_ctx(ns, "task-cancel")
            try:
                try:
                    orig = ts.get_task(ctx.db, int(ns.task_id))
                except ts.TaskNotFound as e:
                    return _task_error_exit(ns, e)
                if orig["status"] in ts.TERMINAL_STATUSES:
                    return _err(ns, "TASK_NOT_ACTIVE",
                                f"task {ns.task_id} is already {orig['status']}",
                                EXIT_LOCK, {"status": orig["status"]})
                res = ctx.task_manager.request_cancel(int(ns.task_id))
                out = {"ok": True, "command": "task", "action": "cancel",
                       "task_id": int(ns.task_id),
                       "status": res.get("status"), "state": res.get("state"),
                       "immediate": bool(res.get("immediate")),
                       "cancelled": bool(res.get("immediate")),
                       "cancel_requested": True}
                if not res.get("ok"):
                    return _err(ns, "TASK_NOT_ACTIVE",
                                f"task {ns.task_id} is already {res.get('status')}",
                                EXIT_LOCK, {"status": res.get("status")})
            except ts.TaskError as e:
                return _task_error_exit(ns, e)
            finally:
                ctx.close()
    elif sub == "retry":
        if alive:
            token = _service_token(root, "cli_owner")
            status, body = _http(
                "POST", base + f"/api/v1/tasks/{int(ns.task_id)}/retry", token,
                {"item_ids": ns.item_ids,
                 "inspection_acknowledged": bool(ns.inspection_acknowledged),
                 "idempotency_key": ns.idempotency_key})
            if status != 200:
                return _task_http_failure(ns, status, body)
            task = body if isinstance(body, dict) else {}
            out = {"ok": True, "command": "task", "action": "retry",
                   "source_task_id": int(ns.task_id),
                   "task_id": task.get("id"),
                   "retried_from": int(ns.task_id),
                   "task": task}
        else:
            ctx = _write_ctx(ns, "task-retry")
            try:
                import types as _types
                from fastapi import HTTPException as _HTTPExc
                import lithub.main as m
                try:
                    orig = ts.get_task(ctx.db, int(ns.task_id))
                except ts.TaskError as e:
                    return _task_error_exit(ns, e)
                body_obj = _types.SimpleNamespace(
                    item_ids=ns.item_ids,
                    inspection_acknowledged=bool(ns.inspection_acknowledged),
                    idempotency_key=ns.idempotency_key)
                try:
                    new_task = m._retry_task_impl(orig, body_obj,
                                                  created_by="cli")
                except ts.TaskError as e:
                    return _task_error_exit(ns, e)
                except _HTTPExc as e:
                    return _http_exception_failure(ns, e)
                except CliError:
                    raise
                except Exception as e:
                    return _err(ns, "RETRY_FAILED", str(e), EXIT_FAIL)
                task, timed_out = _wait_task_local(
                    ctx.db, int(new_task["id"]), 600.0)
                if timed_out:
                    return _err(ns, "TASK_TIMEOUT",
                                f"retry task {new_task['id']} did not finish in time",
                                EXIT_FAIL, {"task_id": new_task["id"]})
                out = {"ok": True, "command": "task", "action": "retry",
                       "source_task_id": int(ns.task_id),
                       "task_id": task.get("id"),
                       "retried_from": int(ns.task_id), "task": task}
            finally:
                ctx.close()
    else:  # cleanup
        if alive:
            token = _service_token(root, "cli_owner")
            status, body = _http(
                "POST", base + f"/api/v1/tasks/{int(ns.task_id)}/cleanup",
                token, {"force": bool(ns.force)})
            if status != 200:
                return _task_http_failure(ns, status, body)
            out = {"ok": True, "command": "task", "action": "cleanup",
                   **(body or {})}
        else:
            ctx = _write_ctx(ns, "task-cleanup")
            try:
                try:
                    res = ts.cleanup_task(ctx.db, int(ns.task_id),
                                          ctx.cfg.root, force=bool(ns.force))
                except ts.TaskError as e:
                    return _task_error_exit(ns, e)
                out = {"ok": True, "command": "task", "action": "cleanup",
                       **res}
            finally:
                ctx.close()
    if _json(ns):
        _emit_json(out)
    else:
        print(f"task {out.get('action')}: {out.get('status') or out.get('state') or 'ok'}")
    return EXIT_OK


def _parse_tool_arguments(ns):
    raw = (ns.arguments_opt if getattr(ns, "arguments_opt", None) is not None
           else getattr(ns, "arguments", None))
    if raw is None or str(raw).strip() == "":
        return {}
    try:
        return json.loads(str(raw))
    except json.JSONDecodeError as e:
        raise CliError("USAGE", f"--arguments 不是合法 JSON: {e}", EXIT_USAGE)


def _cmd_mcp(ns) -> int:
    from .mcp_server import serve
    output = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        ctx = _read_only_ctx(ns, "mcp")
        try:
            ctx.require_db()
            serve(ctx, getattr(sys.stdin, "buffer", sys.stdin), output)
        finally:
            ctx.close()
    return EXIT_OK


def _cmd_tool(ns) -> int:
    sub = getattr(ns, "tool_cmd", None)
    if not sub:
        raise CliError("USAGE",
                       "tool 需要子命令: list|schema|call|confirm", EXIT_USAGE)
    from .ai_tools import service as tool_svc
    from .ai_tools.errors import ToolError
    root = _root(ns)
    remote_metadata = _external_api.get() is not None and sub in ("list", "schema")
    remote_body = None
    if remote_metadata:
        cfg = _read_cfg(ns, root)
        _service_alive(cfg)
        path = "/api/v1/tools"
        if sub == "schema":
            path += f"/{urllib.parse.quote(ns.name, safe='')}/schema"
        status, remote_body = _http("GET", _base_url(cfg) + path, _service_token(root))
        if status != 200:
            return _task_http_failure(ns, status, remote_body)
    if sub == "list":
        tools = remote_body["tools"] if remote_metadata else tool_svc.list_tools()
        out = {"ok": True, "command": "tool", "action": "list",
               "tools": tools, "count": len(tools)}
        if _json(ns):
            _emit_json(out)
        else:
            for t in tools:
                print(f"{t['name']:20} {'read' if t['read_only'] else 'write'}"
                      f"{' destructive' if t['destructive'] else ''}  "
                      f"{t['title']}")
        return EXIT_OK
    if sub == "schema":
        try:
            desc = remote_body if remote_metadata else tool_svc.get_tool_schema(ns.name)
        except ToolError as e:
            return _task_http_failure(
                ns, e.status_code,
                {"error": {"code": e.code, "message": e.message,
                           "details": e.details}})
        out = {"ok": True, "command": "tool", "action": "schema", **desc}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"{desc['name']}: {desc['title']}")
            print(json.dumps(desc["input_schema"], ensure_ascii=False, indent=2))
        return EXIT_OK
    cfg = _read_cfg(ns, root)
    if sub == "call":
        args = _parse_tool_arguments(ns)
        if _dry(ns):
            from .ai_tools import registry as reg
            spec = reg.get(ns.name)
            if spec is None:
                return _err(ns, "tool_not_found", f"unknown tool {ns.name!r}",
                            EXIT_NOT_FOUND)
            try:
                prepared = tool_svc.prepare_payload(spec, args, cfg=cfg)
            except ToolError as e:
                return _task_http_failure(
                    ns, e.status_code,
                    {"error": {"code": e.code, "message": e.message,
                               "details": e.details}})
            out = {"ok": True, "command": "tool", "action": "call",
                   "dry_run": True, "tool_name": ns.name,
                   "batch": prepared["is_batch"],
                   "items_count": prepared["count"],
                   "canonical_args_hash": prepared["canonical_hash"],
                   "policy": tool_svc.policy(cfg),
                   "would": "call tool (may return pending_confirmation)"}
            if _json(ns):
                _emit_json(out)
            else:
                print(f"[dry-run] would call {ns.name} "
                      f"(hash={prepared['canonical_hash'][:12]})")
            return EXIT_OK
        if not _service_alive(cfg):
            return _err(ns, "SERVICE_REQUIRED",
                        "tool call 需要运行中的本地服务(确认流程依赖服务的 boot_id 与人工确认)",
                        EXIT_LOCK)
        token = _service_token(root, "cli_owner")
        base = _base_url(cfg)
        path_name = urllib.parse.quote(str(ns.name), safe="")
        status, body = _http(
            "POST", f"{base}/api/v1/tools/{path_name}/call", token,
            {"arguments": args, "idempotency_key": ns.idempotency_key})
        if status != 200:
            return _task_http_failure(ns, status, body)
        out = {"ok": True, "command": "tool", "action": "call",
               "tool_name": ns.name,
               **(body if isinstance(body, dict) else {"data": body})}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"tool call: {out.get('status')}")
            if out.get("status") == "pending_confirmation":
                print(f"  request_id: {out.get('request_id')}  "
                      "(用 `lithub tool confirm <request_id>` 在真实终端确认)",
                      file=sys.stderr)
        return EXIT_OK
    # confirm
    request_id = str(ns.request_id)
    if _dry(ns):
        req = None
        if _service_alive(cfg):
            token = _service_token(root, "cli_owner")
            status, body = _http(
                "GET", f"{_base_url(cfg)}/api/v1/tools/requests/{request_id}",
                token)
            if status != 200:
                return _task_http_failure(ns, status, body)
            req = body if isinstance(body, dict) else {}
        else:
            ctx = _read_only_ctx(ns, "tool-confirm-dry")
            try:
                if ctx.db is None:
                    return _err(ns, "DB_NOT_FOUND",
                                f"database not found: {ctx.db_path}",
                                EXIT_NOT_FOUND)
                from .services import tooling as tooling_service
                try:
                    req = tooling_service.get_request(ctx.db, request_id)
                except ToolError as e:
                    return _task_http_failure(
                        ns, e.status_code,
                        {"error": {"code": e.code, "message": e.message,
                                   "details": e.details}})
                if req is None:
                    return _err(ns, "request_not_found",
                                f"tool request {request_id} not found",
                                EXIT_NOT_FOUND)
            finally:
                ctx.close()
        out = {"ok": True, "command": "tool", "action": "confirm",
               "dry_run": True, "request_id": request_id,
               "decision": ns.decision,
               "request_status": (req or {}).get("status"),
               "would": f"{ns.decision} tool request {request_id} (real TTY required)"}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[dry-run] {out['would']}")
        return EXIT_OK
    if not (getattr(sys.stdin, "isatty", lambda: False)()
            and getattr(sys.stdout, "isatty", lambda: False)()):
        return _err(
            ns, "NOT_A_TTY",
            "tool confirm 需要真实交互终端(stdin/stdout 都是 TTY);"
            "非交互环境请使用 API 并由本地 UI 或真实终端确认",
            EXIT_REFUSED)
    if not _service_alive(cfg):
        return _err(ns, "SERVICE_REQUIRED",
                    "tool confirm 需要运行中的本地服务", EXIT_LOCK)
    token = _service_token(root, "cli_owner")
    base = _base_url(cfg)
    status, body = _http(
        "GET", f"{base}/api/v1/tools/requests/{urllib.parse.quote(request_id, safe='')}",
        token)
    if status != 200:
        return _task_http_failure(ns, status, body)
    req = body if isinstance(body, dict) else {}
    if req.get("status") != "pending_confirmation":
        return _err(ns, "REQUEST_NOT_PENDING",
                    f"request {request_id} is {req.get('status')}, not pending_confirmation",
                    EXIT_REFUSED, {"status": req.get("status")})
    status, begin = _http("POST", f"{base}/api/v1/auth/cli-tty/begin", token,
                          {"request_id": request_id})
    if status != 200:
        return _task_http_failure(ns, status, begin)
    proof_id = (begin or {}).get("proof_id")
    challenge = (begin or {}).get("challenge")
    preview = req.get("preview") or {}
    try:
        print(f"工具: {req.get('tool_name')}  记录: {request_id}", file=sys.stderr)
        print(f"类型: {'只读' if preview.get('read_only') else '写操作'}"
              f"{' / 批量 %s 项' % preview.get('items_count') if preview.get('batch') else ''}",
              file=sys.stderr)
        print("参数预览: " + json.dumps(preview.get("arguments"),
                                     ensure_ascii=False)[:1500], file=sys.stderr)
        print(f"请在终端输入: confirm {challenge}  (其他输入即取消)", file=sys.stderr)
        sys.stderr.flush()
        entered = sys.stdin.readline()
        entered = (entered or "").strip()
    except (KeyboardInterrupt, EOFError):
        entered = ""
    if entered != f"confirm {challenge}":
        return _err(ns, "NOT_CONFIRMED",
                    "确认词不匹配或已取消;没有执行确认/执行", EXIT_REFUSED)
    status, complete = _http("POST", f"{base}/api/v1/auth/cli-tty/complete",
                             token, {"proof_id": proof_id, "response": entered,
                                     "request_id": request_id})
    if status != 200:
        return _task_http_failure(ns, status, complete)
    proof_token = (complete or {}).get("token")
    status, conf = _http(
        "POST",
        f"{base}/api/v1/tools/requests/{urllib.parse.quote(request_id, safe='')}/confirm",
        token, {"decision": ns.decision, "reason": ns.reason or ""},
        headers={"X-LitHub-CLI-TTY": str(proof_token or "")})
    if status != 200:
        return _task_http_failure(ns, status, conf)
    conf_public = {k: v for k, v in dict(conf or {}).items()
                   if k != "execution_token"}
    if ns.decision == "reject":
        out = {"ok": True, "command": "tool", "action": "confirm",
               "request_id": request_id, "decision": "reject",
               "status": conf_public.get("status"),
               "confirmation": conf_public}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"request {request_id}: rejected")
        return EXIT_OK
    execution_token = (conf or {}).get("execution_token")
    if not execution_token:
        return _err(ns, "CONFIRM_FAILED",
                    "confirm 响应缺少一次性执行票据", EXIT_FAIL,
                    {"request_id": request_id})
    status, executed = _http(
        "POST",
        f"{base}/api/v1/tools/requests/{urllib.parse.quote(request_id, safe='')}/execute",
        token, {"execution_token": execution_token})
    if status != 200:
        return _task_http_failure(ns, status, executed)
    executed_d = executed if isinstance(executed, dict) else {"data": executed}
    out = {"ok": True, "command": "tool", "action": "confirm",
           "request_id": request_id, "decision": "approve",
           "status": executed_d.get("status", "executed"),
           "confirmation": conf_public, "execution": executed_d,
           "result": executed_d.get("result")}
    if _json(ns):
        _emit_json(out)
    else:
        print(f"request {request_id}: executed ({out.get('status')})")
    return EXIT_OK


def _on_acquire_result(ns, body: dict) -> int:
    if _json(ns):
        _emit_json(body)
    else:
        print(f"acquire: task {body.get('task_id')} status={body.get('status')}"
              f" chain={body.get('chain')}")
    return EXIT_OK


def _cmd_acquire(ns) -> int:
    import re as _re
    pids: list[int] = []
    for p in (getattr(ns, "paper_id", None) or []):
        pids.append(int(p))
    raw_ids = str(getattr(ns, "paper_ids", "") or "").strip()
    if raw_ids:
        for tok in _re.split(r"[,\s]+", raw_ids):
            if tok:
                try:
                    pids.append(int(tok))
                except ValueError:
                    raise CliError("USAGE",
                                   f"--paper-ids 中有非整数: {tok!r}", EXIT_USAGE)
    pids = list(dict.fromkeys(pids))
    if not pids:
        raise CliError("USAGE",
                       "acquire 需要 --paper-id 或 --paper-ids(至少一篇文献)",
                       EXIT_USAGE)
    root = _root(ns)
    cfg = _read_cfg(ns, root)
    if len(pids) > 500:
        raise CliError("USAGE", "批量获取一次最多接受 500 篇", EXIT_USAGE)
    names = ns.chain or [cfg.get("acquire.default_chain") or "multisource"]
    chain_name = names[0]
    chain_params = {"chain": chain_name} if len(names) == 1 else {"chains": names}
    notes = []
    if _external_api.get() is None:
        from . import acquire as acquire_mod
        for name in names:
            chain = acquire_mod.get(name, cfg)
            if chain is None:
                return _err(ns, "CHAIN_NOT_FOUND",
                            f"没有名为 '{name}' 的获取链路", EXIT_NOT_FOUND,
                            {"chain": name})
            if _dry(ns):
                ready, note = chain.configured(cfg)
                if not ready:
                    return _err(ns, "NOT_CONFIGURED", note or "链路未配置",
                                EXIT_UNCONFIGURED, {"chain": name})
                if note:
                    notes.append(note)
    if _dry(ns):
        ctx = _read_only_ctx(ns, "acquire-dry")
        try:
            if ctx.db is None:
                return _err(ns, "DB_NOT_FOUND",
                            f"database not found: {ctx.db_path}", EXIT_NOT_FOUND)
            missing = [p for p in pids if not ctx.db.paper_row(p)]
            if missing:
                return _err(ns, "NOT_FOUND",
                            f"paper(s) not found: {missing}", EXIT_NOT_FOUND,
                            {"missing": missing})
        finally:
            ctx.close()
        out = {"ok": True, "command": "acquire", "dry_run": True,
               "chain": chain_name, "paper_ids": pids,
               "convert": bool(ns.convert),
               "idempotency_key": ns.idempotency_key,
               "chains": names, "note": "\n".join(notes),
               "would": "create an acquire task"}
        if _json(ns):
            _emit_json(out)
        else:
            print(f"[dry-run] would acquire {len(pids)} paper(s) via {chain_name}")
        return EXIT_OK
    if _service_alive(cfg):
        token = _service_token(root, "cli_owner")
        base = _base_url(cfg)
        status, resp = _http(
            "POST", base + "/api/v1/acquire/batch", token,
            {"paper_ids": pids, **chain_params,
             "convert": bool(ns.convert),
             "idempotency_key": ns.idempotency_key},
            timeout=180.0 if not ns.wait else 120.0)
        if status != 200:
            return _task_http_failure(ns, status, resp)
        resp = resp if isinstance(resp, dict) else {}
        task_id = resp.get("task_id")
        out = {"ok": True, "command": "acquire", "mode": "service",
               "chain": chain_name, "chains": names, "task_id": task_id,
               "batch_id": resp.get("batch_id"),
               "eligible": resp.get("eligible") or [],
               "rejected": resp.get("rejected") or [],
               "reused": bool(resp.get("reused")),
               "status": "started"}
        if task_id is None:
            out["status"] = "nothing_to_do"
            return _on_acquire_result(ns, out)
        if not ns.wait:
            return _on_acquire_result(ns, out)
        task, timed_out, status, body = _wait_task_online(
            base, token, int(task_id), float(ns.timeout))
        if task is None:
            return _task_http_failure(ns, status, body)
        if timed_out:
            return _err(ns, "TASK_TIMEOUT",
                        f"task {task_id} did not finish within {ns.timeout}s",
                        EXIT_FAIL, {"task_id": task_id, "task": task})
        status_r, result_doc = _http(
            "GET", base + f"/api/v1/tasks/{int(task_id)}/result", token)
        out.update({"status": task.get("status"), "task": task,
                    "result": (result_doc or {}).get("result")
                    if status_r == 200 and isinstance(result_doc, dict) else None})
        bad = task.get("status") in ("failed", "interrupted", "expired")
        if bad:
            return _err(ns, task.get("error_code") or "TASK_FAILED",
                        task.get("error_message") or
                        f"task {task_id} finished as {task.get('status')}",
                        EXIT_FAIL, {"task_id": task_id, "task": task})
        return _on_acquire_result(ns, out)
    # offline: run under the OS write lock and wait for completion (the CLI
    # process owns the workers; exiting early would cancel them)
    ctx = _write_ctx(ns, "acquire")
    try:
        import lithub.main as m
        from fastapi import HTTPException as _HTTPExc
        from .services import tasks as ts
        from .connectors.base import NotConfigured
        try:
            resp = m._start_chain_batch(
                m.AcquireBatchBody(
                    paper_ids=pids, convert=bool(ns.convert),
                    **chain_params, idempotency_key=ns.idempotency_key),
                created_by="cli")
        except _HTTPExc as e:
            return _http_exception_failure(ns, e)
        except NotConfigured as e:
            return _err(ns, "NOT_CONFIGURED", str(e), EXIT_UNCONFIGURED)
        except ts.TaskError as e:
            return _task_error_exit(ns, e)
        resp = resp if isinstance(resp, dict) else {}
        task_id = resp.get("task_id")
        out = {"ok": True, "command": "acquire", "mode": "offline",
               "chain": chain_name, "chains": names, "task_id": task_id,
               "batch_id": resp.get("batch_id"),
               "eligible": resp.get("eligible") or [],
               "rejected": resp.get("rejected") or [],
               "reused": bool(resp.get("reused")),
               "status": "started"}
        if task_id is None:
            out["status"] = "nothing_to_do"
            return _on_acquire_result(ns, out)
        task, timed_out = _wait_task_local(ctx.db, int(task_id),
                                           float(ns.timeout))
        if timed_out:
            return _err(ns, "TASK_TIMEOUT",
                        f"task {task_id} did not finish within {ns.timeout}s",
                        EXIT_FAIL, {"task_id": task_id, "task": task})
        result_doc = ts.get_task_result(ctx.db, int(task_id))
        out.update({"status": task.get("status"), "task": task,
                    "result": result_doc.get("result")})
        bad = task.get("status") in ("failed", "interrupted", "expired")
        if bad:
            return _err(ns, task.get("error_code") or "TASK_FAILED",
                        task.get("error_message") or
                        f"task {task_id} finished as {task.get('status')}",
                        EXIT_FAIL, {"task_id": task_id, "task": task})
        return _on_acquire_result(ns, out)
    finally:
        ctx.close()


# ---------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    except Exception:
        pass
    argv2 = _normalize_argv(raw)
    ap = build_parser()
    try:
        ns = ap.parse_args(argv2)
    except _CliUsageError as e:
        json_mode = "--json" in raw
        if json_mode:
            _emit_json({"ok": False, "command": None,
                        "error": {"code": "USAGE", "message": str(e),
                                  "details": None}})
        print(f"usage error: {e}", file=sys.stderr, flush=True)
        return EXIT_USAGE
    except SystemExit as e:
        return int(e.code or 0)

    if _verbose(ns) and _quiet(ns):
        return _err(ns, "USAGE", "--verbose 与 --quiet 不能同时使用", EXIT_USAGE)

    from .logging_utils import install_log_redaction
    install_log_redaction()
    if _verbose(ns):
        logging.basicConfig(level=logging.DEBUG, stream=sys.stderr,
                            format="%(levelname)s %(name)s: %(message)s")
    elif _quiet(ns):
        logging.basicConfig(level=logging.ERROR, stream=sys.stderr,
                            format="%(levelname)s %(name)s: %(message)s")

    # never hand the service / network clients a shell/IDE proxy environment
    try:
        from .desktop import _drop_proxy_env
        dropped = _drop_proxy_env()
        if dropped and (_verbose(ns) or not _quiet(ns)):
            print(f"ignoring shell proxy variables: {', '.join(dropped)}",
                  file=sys.stderr, flush=True)
    except Exception:
        pass

    cmd = getattr(ns, "command", None)
    handler = {
        "version": _cmd_version, "doctor": _cmd_doctor, "libraries": _cmd_libraries,
        "selftest": _cmd_selftest, "desktop": _cmd_desktop,
        "serve": _cmd_serve, "search": _cmd_search, "paper": _cmd_paper,
        "import": _cmd_import, "backup": _cmd_backup, "verify": _cmd_verify,
        "restore": _cmd_restore, "repair": _cmd_repair,
        "migrate": _cmd_migrate, "recover-copy": _cmd_recover_copy, "links": _cmd_links, "quality": _cmd_library_check, "portable": _cmd_library_check,
        "unlock": _cmd_unlock,
        "client": _cmd_client, "acquire": _cmd_acquire,
        "task": _cmd_task, "tool": _cmd_tool, "mcp": _cmd_mcp,
    }.get(cmd or "desktop")
    api_url = str(getattr(ns, "api_url", os.environ.get("LITHUB_API_URL", ""))).strip()
    api_token = str(getattr(ns, "api_token", os.environ.get("LITHUB_API_TOKEN", ""))).strip()
    external = None
    if api_url or api_token or hasattr(ns, "api_url") or hasattr(ns, "api_token"):
        if not api_token:
            return _err(ns, "EXTERNAL_TOKEN_REQUIRED",
                        "外部 API 模式需要受限客户端 token", EXIT_REFUSED)
        if api_url:
            try:
                parsed = urllib.parse.urlsplit(api_url)
                valid_url = (
                    parsed.scheme in ("http", "https") and bool(parsed.hostname)
                    and parsed.username is None and not parsed.query and not parsed.fragment)
            except ValueError:
                valid_url = False
            if not valid_url:
                return _err(ns, "INVALID_API_URL", "外部 API 地址无效", EXIT_USAGE)
        if cmd not in ("tool", "task", "acquire"):
            return _err(ns, "EXTERNAL_COMMAND_UNSUPPORTED",
                        "外部 API 模式支持 tool、task 和 acquire", EXIT_REFUSED)
        external = (api_url.rstrip("/"), api_token)
    external_context = _external_api.set(external)
    try:
        return int(handler(ns))
    except CliError as e:
        return _err(ns, e.code, e.message, e.exit_code, e.details)
    except SystemExit as e:
        return int(e.code or 0)
    except KeyboardInterrupt:
        return EXIT_OK if cmd == "serve" else 130
    except BrokenPipeError:
        return EXIT_OK
    except ImportError as e:
        from .logging_utils import redact
        name = getattr(e, "name", None) or str(e)
        msg = redact(f"缺少依赖模块 {name}; 请执行 pip install -r requirements.txt")
        if _verbose(ns):
            import traceback
            print(redact(traceback.format_exc()), file=sys.stderr)
        return _err(ns, "MISSING_DEPENDENCY", msg, EXIT_UNCONFIGURED)
    except Exception as e:
        from .core.bootstrap import BootstrapError
        from .core.lock import LockError
        from .logging_utils import redact
        if isinstance(e, BootstrapError):
            ec = (EXIT_NOT_FOUND if e.code == "DB_NOT_FOUND" else
                  EXIT_REFUSED if e.code == "REAL_LIBRARY_REFUSED" else
                  EXIT_LOCK if e.code == "NO_CONTEXT" else EXIT_FAIL)
            return _err(ns, e.code, str(e), ec, e.details)
        if isinstance(e, LockError):
            holder = getattr(e, "holder", None)
            return _err(ns, "LOCK_HELD", str(e), EXIT_LOCK,
                        {"holder": holder,
                         "lock_path": getattr(e, "lock_path", None)})
        msg = redact(f"{type(e).__name__}: {e}")
        if _verbose(ns):
            import traceback
            print(redact(traceback.format_exc()), file=sys.stderr)
        return _err(ns, "UNEXPECTED_ERROR", msg, EXIT_FAIL)
    finally:
        _external_api.reset(external_context)
