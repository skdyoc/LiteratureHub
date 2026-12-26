"""Desktop entry point: everything start.bat does, as one program.

    python -m lithub desktop [--ui app|none] [--no-browser] [--selftest] [--data-root DIR]
    python -m lithub.desktop ...        # legacy module entry (kept)
    LiteratureHub.exe                   # the frozen Windows build

Order: drop any shell proxy -> load config (first use copies the shipped
template to config/config.local.json) -> already running? just attach ->
take the single write lease + create the AppContext -> first-run import ->
serve -> open the interface.

Which interface is a command line choice (no config switch):

    app       the desktop window (lithub/app/, PySide6). The service runs in
              a background thread and the window is the main thread.
    none      serve only (--no-browser is a compatibility alias).

The HTML browser page has been removed; there is no browser fallback when
PySide6 is unavailable (the reason is printed and the command exits 1).
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

#: never hand the service a machine/IDE proxy - the rule start.bat opens with.
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
               "http_proxy", "https_proxy", "all_proxy")

#: how long to let the service's own shutdown sequence finish once the window
#: has asked for it (POST /api/shutdown: 1.5 s, then a Chrome sweep with a
#: 25 s timeout, then it exits)
_SHUTDOWN_WAIT = 35.0

#: interfaces that still exist (app window or serve-only)
UI_CHOICES = ("app", "none")

#: public health endpoint used for liveness probes (no token required)
_HEALTH_PATH = "/api/v1/health"


def _drop_proxy_env() -> list[str]:
    """Clear the proxy variables; returns the ones that were set."""
    from .proxy_env import capture
    capture()
    cleared = []
    for name in _PROXY_VARS:
        if os.environ.get(name):
            cleared.append(name)
            os.environ.pop(name, None)
    return cleared


def _opener():
    # the loopback probe must never be routed through a proxy either
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def alive(base_url: str) -> bool:
    """Is a LiteratureHub service already answering on this address?"""
    try:
        with _opener().open(f"{base_url}{_HEALTH_PATH}", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def service_info(base_url: str) -> dict | None:
    """Read the public health identity without sending a bearer token."""
    try:
        with _opener().open(f"{base_url}{_HEALTH_PATH}", timeout=2) as r:
            if r.status != 200:
                return None
            import json
            data = json.loads(r.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _service_identity_matches(base_url: str, root: Path) -> bool:
    from .config import Config
    from .core.libraries import path_key
    from .core.lock import read_lock_info, probe_lock
    from .versions import API_PROTOCOL_VERSION
    info = service_info(base_url)
    if not info or info.get("service") != "LiteratureHub":
        return False
    holder = read_lock_info(root) or {}
    return bool(info.get("status") == "ok"
                and info.get("protocol") == API_PROTOCOL_VERSION
                and info.get("root_key") == path_key(root)
                and info.get("db_key") == path_key(Config.load(root, write_local=False).db_path())
                and holder.get("boot_id") and holder["boot_id"] == info.get("boot_id")
                and probe_lock(root).get("held") is True)


def _load_desktop_token(root: Path | None) -> str:
    """Read the desktop_owner token from the DPAPI credential file (if any)."""
    try:
        from .auth.owner import load_owner_credentials
        cred = load_owner_credentials(root) if root is not None else None
        return cred.token("desktop_owner") if cred is not None else ""
    except Exception:
        return ""


def bootstrap(cfg, ctx=None) -> int:
    """First-run step: create the database and import the default literature
    root (library.default_root) once while the db is still empty.  Uses the
    AppContext's single Database (never opens a second one)."""
    from .core.bootstrap import bootstrap as core_bootstrap
    from .core.bootstrap import current_context
    from .importer import import_root

    own = False
    if ctx is None:
        cur = current_context()
        if cur is not None and not cur.closed and \
                Path(cur.cfg.root).resolve() == Path(cfg.root).resolve():
            ctx = cur
        else:
            ctx = core_bootstrap(cfg.root, mode="write", command="first-run",
                                 activate=False, allow_real_data=True)
            own = True
    try:
        db = ctx.db
        stats = db.stats()
        if stats["papers"]:
            print(f"[first-run] db ready: {stats['papers']} papers, "
                  f"{stats['files']} files - skip import")
            return 0
        root = cfg.get("library.default_root")
        if not root:
            print("[first-run] empty db and no library.default_root configured "
                  "- will start empty (use the UI import button)")
            return 0
        root_path = Path(root)
        if not root_path.is_dir():
            print(f"[first-run] library.default_root not found: {root} - skip")
            return 0
        print(f"[first-run] importing default root (non-destructive): {root}")
        report = import_root(root_path, db, enrich=False)  # offline, fast
        print(f"[first-run] imported {len(report.papers)} papers, "
              f"{report.scan_stats.get('linked', 0)} pdf<->md links, "
              f"{len(report.errors)} errors")
        return 0
    finally:
        if own:
            ctx.close()


def _gui_available() -> tuple[bool, str]:
    """Can the desktop window be opened on this machine? -> (yes/no, reason)."""
    try:
        from .app import qtsetup
        qtsetup.ensure()            # works around an old ICU shadowing the system one
        import PySide6
        from PySide6 import QtWidgets  # noqa: F401
        return True, f"PySide6 {PySide6.__version__} / Qt {PySide6.QtCore.qVersion()}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def open_app_window(base: str, owns_service: bool,
                    token: str | None = None, root=None) -> tuple[int, bool]:
    """The desktop window (lithub/app/). With our own service behind it the
    window is the on/off switch; attached to somebody else's it is just a window.
    -> (exit code, whether the window asked ITS service to stop on the way out)."""
    from .app.gui import run_app

    return run_app(base=base, owns_service=owns_service, token=token, root=root)


def selftest(cfg) -> int:
    """Check the installation without starting the server (`--selftest`).
    -> 0 when every component is usable."""
    import platform

    from .config import default_root, frozen
    from .db import sqlite_selftest

    failed = []

    def report(label: str, ok: bool, detail: str = "") -> None:
        print(f"  {label:9} {'ok  ' if ok else 'FAIL'}  {detail}")
        if not ok:
            failed.append(label)

    print("=== LiteratureHub self-test ===")
    print(f"  {'python':9} ok    {platform.python_version()} "
          f"({platform.system()} {platform.architecture()[0]}"
          f"{', frozen build' if frozen() else ', from source'})")

    try:
        ver = sqlite_selftest()
        report("sqlite", True, f"{ver}, FTS5 with trigram tokenizer")
    except Exception as e:
        report("sqlite", False, f"{type(e).__name__}: {e}")

    try:
        import pymupdf
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "LiteratureHub self-test")
        data = doc.tobytes()
        doc.close()
        with pymupdf.open(stream=data, filetype="pdf") as check:
            ok = check.page_count == 1 and "self-test" in check[0].get_text()
        report("pdf", ok, f"PyMuPDF {pymupdf.VersionBind}")
    except Exception as e:
        report("pdf", False, f"{type(e).__name__}: {e}")

    try:
        import fastapi
        import httpx  # noqa: F401
        import markdown  # noqa: F401
        try:
            import python_multipart  # noqa: F401  (`multipart` is the deprecated alias)
        except ImportError:
            import multipart  # noqa: F401
        import pydantic  # noqa: F401
        import requests  # noqa: F401
        import uvicorn
        import websocket  # noqa: F401
        # module attributes, not importlib.metadata: a frozen exe carries no
        # package metadata, so version() would report a working install as broken
        report("api", True, f"fastapi {fastapi.__version__}, "
                            f"uvicorn {uvicorn.__version__}, "
                            f"pydantic {pydantic.VERSION}")
    except Exception as e:
        report("api", False, f"{type(e).__name__}: {e}")

    try:
        from .app import qtsetup
        worked_around = qtsetup.ensure()
        import PySide6
        detail = f"PySide6 {PySide6.__version__} / Qt {PySide6.QtCore.qVersion()}"
        # what had to be put right before Qt could be loaded on THIS machine - said plainly,
        # because it is the first thing to look at when the window misbehaves. Including what
        # could NOT be put right (a runtime file that did not load): never silently skipped
        copies = qtsetup.runtime_copies_next_to_python()
        missed = qtsetup.unloaded_runtime()
        ahead = qtsetup.shadowed_runtime()
        if copies or missed or ahead:
            by_place: dict[tuple[str, str], list[str]] = {}
            for name, path, version in copies:
                by_place.setdefault((str(Path(path).parent), version), []).append(name)
            said = [f"{place} 里有同名的 {version}:{'、'.join(names)}"
                    for (place, version), names in by_place.items()]
            said += [f"没能放进进程:{name}({why})" for name, why in missed]
            said += [f"同名文件先在进程里:{name} ← {path}" for name, path in ahead]
            detail += (f"  (先加载了 PySide6 自带的 VC++ 运行库 {len(qtsetup.runtime_preloaded())} 个:"
                       + ";".join(said) + ")")
        if worked_around:
            detail += f"  (预加载了系统 ICU {', '.join(worked_around)}:环境里有旧副本抢在前面)"
        report("gui", True, detail)
    except Exception as e:
        report("gui", False, f"{type(e).__name__}: {e}")

    root = Path(getattr(cfg, "root", None) or default_root())
    try:
        probe = root / ".write-test"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        report("data", True, f"{root} is writable")
    except Exception as e:
        report("data", False, f"{root}: {type(e).__name__}: {e}")

    try:
        from .connectors.cdp import CdpDownloader
        want = cfg.get("connectors.cdp.chrome_path")
        found = (Path(want) if want and Path(want).exists()
                 else next((Path(c) for c in CdpDownloader._FALLBACK_CHROMES
                            if Path(c).exists()), None))
        report("browser", found is not None,
               str(found) if found else
               "none found - set connectors.cdp.chrome_path")
    except Exception as e:
        report("browser", False, f"{type(e).__name__}: {e}")

    host = str(cfg.get("app.host", "127.0.0.1"))
    port = int(cfg.get("app.port", 8765) or 8765)
    try:
        import socket
        with socket.socket() as s:
            s.bind((host, port))
        report("port", True, f"{host}:{port} is free")
    except OSError:
        running = alive(f"http://{host}:{port}")
        report("port", running, f"{host}:{port} is in use - "
                                + ("by a running LiteratureHub" if running
                                   else "by another program"))

    # optional: these only enable their feature
    for label, key in (("Scopus search", "connectors.elsevier.api_key_file"),
                       ("PDF to Markdown", "connectors.mineru.token_file"),
                       ("AI", "connectors.ai.api_key_file")):
        f = cfg.get(key)
        print(f"  {'key':9} --   {label}: "
              + ("configured" if f and cfg.resolve_data_path(f).is_file()
                 else "not configured (optional)"))

    print("=== " + ("all checks passed" if not failed
                    else "FAILED: " + ", ".join(failed)) + " ===")
    return 1 if failed else 0


def _serve_in_thread(app, host: str, port: int):
    """uvicorn in a background thread so the main thread is free for the window.
    uvicorn only installs signal handlers in the main thread, so this is safe."""
    import uvicorn
    from .logging_utils import uvicorn_log_config

    server = uvicorn.Server(uvicorn.Config(
        app, host=host, port=port, log_level="info",
        log_config=uvicorn_log_config("info")))
    thread = threading.Thread(target=server.run, daemon=True, name="uvicorn")
    thread.start()
    return server, thread


def _wait_for_service(server, thread, base: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not thread.is_alive():       # it died: e.g. the port was just taken
            return False
        if alive(base):
            return True
        time.sleep(0.5)
    return alive(base)


def main(argv: list[str] | None = None) -> int:
    try:
        from .logging_utils import install_log_redaction
        install_log_redaction()
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        prog="LiteratureHub",
        description="本地文献管理系统。关闭 app 窗口或这个控制台(或界面里的「关闭后台服务」)即停止。")
    ap.add_argument("--no-browser", action="store_true",
                    help="兼容旧参数:只起服务、不打开界面(等同 --ui none)")
    ap.add_argument("--ui", default=None,
                    help="启动后打开什么:app(默认)=桌面 app 窗口; none=只起服务")
    ap.add_argument("--choose-library", action="store_true", help="启动时列出本机文献库")
    ap.add_argument("--data-root", default=None,
                    help="数据根目录(默认: 程序所在目录/项目根; 用于隔离的数据副本)")
    ap.add_argument("--selftest", action="store_true",
                    help="check the installation (SQLite, PDF library, API stack, "
                         "desktop window, browser, data folder, port) and exit")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if a.ui not in (None, "app", "none"):
        print(f"[ERROR] HTML 前端已移除，--ui 只支持 app|none"
              f"(收到 {a.ui!r});只起服务请用 --ui none 或 --no-browser。",
              file=sys.stderr, flush=True)
        return 2

    try:
        # line-buffered: with stdout redirected to a pipe or file, every line arrives at once
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    try:
        sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("LiteratureHub")
        except Exception:
            pass
    dropped = _drop_proxy_env()
    if dropped:
        print(f"ignoring shell proxy variables: {', '.join(dropped)}")

    from .config import Config, default_root
    from .core import bootstrap as core_bootstrap
    from .core.lock import LockError, LockHeldError

    from .core import libraries
    from .config import frozen
    root = Path(a.data_root).resolve() if a.data_root else default_root()
    ui = a.ui or ("none" if a.no_browser else "app")
    interactive = ui == "app" and not a.selftest
    installed = frozen() and (Path(sys.executable).parent / "installed.flag").is_file()
    portable_new = frozen() and not installed and not (root / "data").exists()
    selection = (installed or a.choose_library or portable_new) and not a.data_root and interactive
    if selection and (a.choose_library or not libraries.auto_open(root)):
        from .app.ui.welcome import choose
        root = choose(libraries.home() / "Libraries" / "我的文献库")
        if root is None:
            return 0
    try:
        if not root.exists():
            root.mkdir(parents=True, exist_ok=True)
        os.chdir(root)          # same as start.bat's `cd /d "%~dp0"`
    except OSError as e:
        print(f"[ERROR] 数据根目录不可用 {root}: {e}", file=sys.stderr)
        return 1
    if a.selftest:
        # first use creates config/config.local.json (no DB / no lock created)
        try:
            cfg = Config.load(root)
        except Exception as e:
            print(f"[ERROR] {type(e).__name__}: {e}", file=sys.stderr)
            return 1
        return selftest(cfg)

    try:
        cfg0 = Config.load(root, write_local=False)
    except Exception as e:
        print(f"[ERROR] 配置读取失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    host = str(cfg0.get("app.host", "127.0.0.1"))
    port = int(cfg0.get("app.port", 8765) or 8765)
    base = f"http://{host}:{port}"
    ui = a.ui or ("none" if a.no_browser else "app")
    interface = {"app": "app 窗口", "none": "只起服务,不打开界面"}[ui]
    print("=== LiteratureHub ===")
    print(f"data folder : {root}")
    print(f"config file : {libraries.profile(root) / 'config' / 'config.local.json'}")
    print(f"server      : {base} (API: {base}/api/v1)")
    print(f"interface   : {interface}")
    print("stop        : close the app window / this console, or use 关闭后台服务 in the interface")

    if alive(base):
        if not _service_identity_matches(base, root):
            print("[ERROR] 该端口已有 LiteratureHub 服务，但不是当前文献库，"
                  "为避免把凭据发给错误实例，已停止附着。", file=sys.stderr)
            return 3
        print("server already running")
        if ui == "app":
            print("attaching the app window to it - closing the window leaves that server running")
            if selection:
                libraries.remember(root)
            return open_app_window(base, owns_service=False,
                                   token=_load_desktop_token(root), root=root)[0]
        return 0

    if cfg0.db_path().is_file() and cfg0.db_path().stat().st_size:
        state = libraries.inspect_library(root)
        if not state["ok"] or state.get("needs_migration"):
            if not interactive:
                print("文献库需要检查或升级，请先使用 migrate --check。", file=sys.stderr)
                return 4
            from .app.ui.welcome import review
            if not review(root, state):
                if selection:
                    libraries.forget_selection()
                    return 0
                return 4
    try:
        ctx = core_bootstrap.bootstrap(root, mode="write", command="desktop",
                                       allow_real_data=True)
    except LockHeldError as e:
        print(f"[ERROR] 无法取得写锁: {e}", file=sys.stderr)
        print("        (另一个 LiteratureHub 进程正在使用这份数据；查看 data/.lithub.lock 可确认持有者)",
              file=sys.stderr)
        return 3
    except LockError as e:
        print(f"[ERROR] 写锁不可用: {type(e).__name__}: {e}", file=sys.stderr)
        return 3
    except Exception as e:
        print(f"[ERROR] 启动失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    try:
        if selection:
            libraries.remember(root)
        rc = bootstrap(ctx.cfg, ctx=ctx)
        if rc:
            return rc
        if ui == "none":
            import uvicorn
            from .main import app
            try:
                uvicorn.run(app, host=host, port=port, log_level="info")
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
                return code
            return 0

        ok, reason = _gui_available()
        if not ok:
            print(f"[ERROR] 打不开 app 窗口: {reason}", file=sys.stderr)
            print("        修复:pip install -r requirements.txt(需要 PySide6-Essentials)。",
                  file=sys.stderr)
            print("        HTML 前端已移除,不会回退浏览器;只起服务可用 --ui none 或 --no-browser。",
                  file=sys.stderr)
            return 1

        from .main import app
        server, thread = _serve_in_thread(app, host, port)
        if not _wait_for_service(server, thread, base, 60) or not _service_identity_matches(base, root):
            print(f"[ERROR] the server could not start on {base} - the port may be taken "
                  "by another program, or config/config.local.json is not valid JSON.",
                  file=sys.stderr)
            try:
                server.should_exit = True
                thread.join(timeout=5)
            except Exception:
                pass
            return 1
        token = ctx.owner.token("desktop_owner") if ctx.owner is not None else ""
        code, shutdown_sent = open_app_window(base, owns_service=True, token=token, root=root)
        # The window's close already asked the service to stop (POST /api/shutdown):
        # give it time to finish (cancel batches, close Chrome, close the DB and
        # release the write lock) before returning.
        end = time.time() + _SHUTDOWN_WAIT
        while shutdown_sent and thread.is_alive() and time.time() < end:
            thread.join(timeout=0.25)
        if thread.is_alive():
            print("[WARN] " + ("the service did not finish its shutdown in time"
                               if shutdown_sent else "the window closed without stopping the service")
                  + " - stopping it now", flush=True)
            server.should_exit = True
            thread.join(timeout=8)
            if thread.is_alive():
                print("[WARN] the server did not stop - releasing the lock and exiting anyway",
                      flush=True)
                ctx.close()
                os._exit(code)
        return code
    finally:
        ctx.close()


def run() -> int:
    """main() plus what a double-clicked exe needs: a reason, and a window
    that stays open long enough to read it."""
    try:
        return main()
    except SystemExit as e:          # uvicorn exits non-zero when it cannot bind
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if code:
            print(f"[ERROR] the server could not start (exit code {code}). "
                  "Most often the port is taken by another program, or "
                  "config/config.local.json is not valid JSON.")
        return code
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        return 1
    finally:
        if sys.stdin is not None and sys.stdin.isatty() and not sys.argv[1:]:
            try:
                input("\nPress Enter to close this window...")
            except EOFError:
                pass


if __name__ == "__main__":
    raise SystemExit(run())
