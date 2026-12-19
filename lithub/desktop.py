"""Desktop entry point: everything start.bat does, as one program.

    python -m lithub.desktop            # from source
    LiteratureHub.exe                   # the frozen Windows build

Same order as start.bat: drop any shell proxy -> load the config (first use
copies the shipped template to config/config.local.json) -> already running?
just attach -> create the db, import the default root if configured -> serve
-> open the interface once it answers.

Which interface is a switch (「启动后打开哪个界面」, app.ui) - the user decides:

    app       the desktop window (lithub/app/, PySide6). The service runs in a
              background thread and the window is the main thread: closing the
              window stops the service and ends the program.
    browser   the page at http://host:port/ in the browser (the original way).
    none      serve only (--no-browser / --ui none).

`--ui app|browser|none` overrides the setting for one launch. When the
service was already started by someone else, the window just attaches to it
and closing it leaves that server running.

The console window is the on/off switch, exactly like the server window
start.bat opens: close it (or press Ctrl+C, or use 关闭后台服务 in the
interface) to stop.
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

#: never hand the service a machine/IDE proxy - the rule start.bat opens with.
#: requests reads HTTP(S)_PROXY: MinerU (domestic) gets its connection reset
#: through a foreign exit, and publisher requests lose institutional-IP access.
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
               "http_proxy", "https_proxy", "all_proxy")

#: how long the browser opener keeps polling the service before giving up
_READY_TRIES = 150          # x 2s

#: how long to let the service's own shutdown sequence finish once the window has asked for
#: it (POST /api/shutdown: 1.5 s, then a Chrome sweep with a 25 s timeout, then it exits)
_SHUTDOWN_WAIT = 35.0

#: what to open once the service answers (see the module docstring)
UI_CHOICES = ("app", "browser", "none")


def _drop_proxy_env() -> list[str]:
    """Clear the proxy variables; returns the ones that were set."""
    cleared = []
    for name in _PROXY_VARS:
        if os.environ.get(name):
            cleared.append(name)
            os.environ.pop(name, None)
    return cleared


def _opener():
    # the loopback probe must never be routed through a proxy either
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def alive(base_url: str) -> bool:
    """Is a LiteratureHub service already answering on this address?"""
    try:
        with _opener().open(f"{base_url}/api/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def bootstrap(cfg) -> int:
    """First-run step: the database is created by opening it, and the default
    literature root (library.default_root) is imported once, while the db is
    still empty. A no-op on every later start."""
    from .db import Database
    from .importer import import_root

    db = Database(cfg.db_path())
    try:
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
        db.close()


def _open_browser(base: str, quiet: bool) -> None:
    if not quiet:
        webbrowser.open(f"{base}/")


def _ui_choice(cfg, override: str | None = None) -> str:
    """Which interface to open: a command-line choice beats the setting
    (「启动后打开哪个界面」), a bad value in the config falls back to app."""
    from . import settings

    if override:
        return override
    return str(settings.value(cfg, settings.builtin("app.ui")) or "app")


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


def _ask_browser_fallback(reason: str) -> bool:
    """The app window cannot open. Say why and how to fix it, then ask whether
    to use the browser page this once - that is the user's call, not ours.
    Without an interactive terminal nobody can answer, so the browser page it
    is, with a loud warning."""
    print(f"[WARN] 打不开 app 窗口: {reason}")
    print("       修复:pip install -r requirements.txt(缺 PySide6-Essentials),或把"
          "「⚙ 设置 → 界面 → 启动后打开哪个界面」改成浏览器页面。")
    if sys.stdin is None or not sys.stdin.isatty():
        print("[WARN] 这不是交互终端,没人能回答——这一次改用浏览器页面打开")
        return True
    try:
        answer = input("这一次改用浏览器页面打开吗?([Y]/n) ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("", "y", "yes", "是")


def open_app_window(base: str, owns_service: bool) -> tuple[int, bool]:
    """The desktop window (lithub/app/). With our own service behind it the
    window is the on/off switch; attached to somebody else's it is just a window.
    -> (exit code, whether the window asked ITS service to stop on the way out)."""
    from .app.gui import run_app

    return run_app(base=base, owns_service=owns_service)


def selftest(cfg) -> int:
    """Check the installation without starting the server - what to ask for
    when the exe does not work on someone's machine (`LiteratureHub.exe
    --selftest`). -> 0 when every component is usable."""
    import platform
    import sqlite3

    from .config import default_root, frozen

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
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        con.close()
        report("sqlite", True, f"{sqlite3.sqlite_version}, FTS5 with trigram tokenizer")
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
        report("web", True, f"fastapi {fastapi.__version__}, "
                            f"uvicorn {uvicorn.__version__}, "
                            f"pydantic {pydantic.VERSION}")
    except Exception as e:
        report("web", False, f"{type(e).__name__}: {e}")

    try:
        import lithub.main as m
        report("app", (m.WEB_DIR / "index.html").is_file(), f"frontend at {m.WEB_DIR}")
    except Exception as e:
        report("app", False, f"{type(e).__name__}: {e}")

    # the desktop window: only a failure when the interface is set to it
    # (with the browser page selected it is an optional extra, reported as --)
    ui = _ui_choice(cfg)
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
        ahead = qtsetup.shadowed_runtime()      # not older than PySide6's, or ensure() had refused above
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
        report("gui", ui != "app",
               f"{type(e).__name__}: {e}" + ("" if ui != "app" else "  <- 界面设的是 app 窗口"))

    root = default_root()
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

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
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
    ap = argparse.ArgumentParser(
        prog="LiteratureHub",
        description="本地文献管理系统。关闭 app 窗口或这个控制台(或界面里的「关闭后台服务」)即停止。")
    ap.add_argument("--no-browser", action="store_true",
                    help="open nothing once the service is up (same as --ui none)")
    ap.add_argument("--ui", choices=UI_CHOICES, default=None,
                    help="what to open once the service answers: app window (default), "
                         "the browser page, or none. Overrides the "
                         "「启动后打开哪个界面」setting for this launch only")
    ap.add_argument("--selftest", action="store_true",
                    help="check the installation (SQLite, PDF library, web stack, frontend, "
                         "desktop window, browser, data folder, port) and exit")
    a = ap.parse_args(argv)

    try:
        # line-buffered: with stdout redirected to a pipe or file, every line arrives at once
        # (a block-buffered [ERROR] or self-test report is lost when the process dies)
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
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
    root = default_root()
    os.chdir(root)          # same as start.bat's `cd /d "%~dp0"`
    # first use: creates config/config.local.json from the shipped template
    cfg = Config.load()
    if a.selftest:
        return selftest(cfg)
    host = str(cfg.get("app.host", "127.0.0.1"))
    port = int(cfg.get("app.port", 8765) or 8765)
    base = f"http://{host}:{port}"
    # --no-browser keeps its old meaning (open nothing); an explicit --ui wins
    ui = _ui_choice(cfg, a.ui or ("none" if a.no_browser else None))
    interface = {"app": f"app 窗口(浏览器页面也在 {base}/)",
                 "browser": f"浏览器页面 {base}/",
                 "none": "只起服务,不打开界面"}[ui]
    print("=== LiteratureHub ===")
    print(f"data folder : {root}")
    print(f"config file : {root / 'config' / 'config.local.json'}")
    print(f"server      : {base}/")
    print(f"interface   : {interface}")
    print("stop        : close the app window / this console, or use 关闭后台服务 in the interface")

    if alive(base):
        print("server already running")
        if ui == "app":
            print("attaching the app window to it - closing the window leaves that server running")
            return open_app_window(base, owns_service=False)[0]
        _open_browser(base, ui != "browser")
        return 0

    bootstrap(cfg)

    if ui == "app":
        ok, reason = _gui_available()
        if not ok:
            if not _ask_browser_fallback(reason):
                return 1
            ui = "browser"

    if ui != "app":
        # lithub.main loads the config and opens the database at import, so the
        # cwd, the environment and the first-run step must all be done by now.
        import uvicorn
        from .main import app

        opener = _opener()

        def _when_ready() -> None:
            for _ in range(_READY_TRIES):
                try:
                    with opener.open(f"{base}/api/version", timeout=2):
                        _open_browser(base, ui != "browser")
                        return
                except Exception:
                    time.sleep(2)
            print("[WARN] the server did not answer in time - "
                  "open the address above by hand")

        threading.Thread(target=_when_ready, daemon=True).start()
        uvicorn.run(app, host=host, port=port, log_level="info")
        return 0

    # app window: the service in a background thread, the window on the main thread.
    # lithub.main loads the config and opens the database at import, so the cwd,
    # the environment and the first-run step must all be done by now.
    from .main import app

    server, thread = _serve_in_thread(app, host, port)
    if not _wait_for_service(server, thread, base, 60):
        print(f"[ERROR] the server could not start on {base} - the port may be taken "
              "by another program, or config/config.local.json is not valid JSON.")
        return 1
    code, shutdown_sent = open_app_window(base, owns_service=True)
    # The window's close already asked the service to stop (POST /api/shutdown): that request
    # cancels the batches, closes the dedicated Chrome and then ends this process itself. Give
    # it time to finish all of that - returning now would cut the sequence off and leave the
    # browser window open. The backstop below is for when the request never got through, or
    # the sequence did not complete.
    end = time.time() + _SHUTDOWN_WAIT
    while shutdown_sent and thread.is_alive() and time.time() < end:
        thread.join(timeout=0.25)
    if thread.is_alive():
        print("[WARN] " + ("the service did not finish its shutdown in time"
                           if shutdown_sent else "the window closed without stopping the service")
              + " - stopping it now")
        server.should_exit = True
        thread.join(timeout=8)
        if thread.is_alive():
            print("[WARN] the server did not stop - exiting anyway "
                  "(the database lock is released with the process)")
            os._exit(code)
    return code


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
