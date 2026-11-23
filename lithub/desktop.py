"""Desktop entry point: everything start.bat does, as one program.

    python -m lithub.desktop            # from source
    LiteratureHub.exe                   # the frozen Windows build

Same order as start.bat: drop any shell proxy -> load the config (first use
copies the shipped template to config/config.local.json) -> already running?
just open the browser -> create the db, import the default root if configured
-> serve -> open the browser once it answers.

The console window is the on/off switch, exactly like the server window
start.bat opens: close it (or press Ctrl+C, or use 关闭后台服务 in the page)
to stop.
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="LiteratureHub",
        description="本地文献管理系统。关闭这个窗口(或页面里的「关闭后台服务」)即停止。")
    ap.add_argument("--no-browser", action="store_true",
                    help="start the service but do not open the browser")
    ap.add_argument("--selftest", action="store_true",
                    help="check the installation (SQLite, PDF library, web stack, "
                         "browser, data folder, port) and exit")
    a = ap.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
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
    print("=== LiteratureHub ===")
    print(f"data folder : {root}")
    print(f"config file : {root / 'config' / 'config.local.json'}")
    print(f"server      : {base}/")
    print("stop        : close this window, or use 关闭后台服务 in the page")

    if alive(base):
        print("server already running - opening the browser")
        _open_browser(base, a.no_browser)
        return 0

    bootstrap(cfg)

    # lithub.main loads the config and opens the database at import, so the
    # cwd, the environment and the first-run step must all be done by now.
    import uvicorn
    from .main import app

    opener = _opener()

    def _when_ready() -> None:
        for _ in range(_READY_TRIES):
            try:
                with opener.open(f"{base}/api/version", timeout=2):
                    _open_browser(base, a.no_browser)
                    return
            except Exception:
                time.sleep(2)
        print("[WARN] the server did not answer in time - "
              "open the address above by hand")

    threading.Thread(target=_when_ready, daemon=True).start()
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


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
