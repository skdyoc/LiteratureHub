"""Desktop entry point (python -m lithub.desktop / the frozen exe): where the
user's data lives, and the start-up order start.bat established.

These tests never touch the real data folder: the frozen ones point
sys.executable at tmp_path, the rest build a throw-away config.
"""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from lithub import config, desktop, settings


def _freeze(monkeypatch, exe) -> None:
    """Pretend to be a PyInstaller build whose exe sits at `exe`."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(exe.parent / "_internal"),
                        raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))


# ---- where things live ------------------------------------------------------

def test_from_source_the_data_root_is_the_project_folder():
    assert not config.frozen()
    assert config.default_root() == config.PACKAGE_ROOT


def test_frozen_data_root_is_the_exe_folder(tmp_path, monkeypatch):
    exe = tmp_path / "app" / "LiteratureHub.exe"
    _freeze(monkeypatch, exe)
    assert config.frozen()
    assert config.default_root() == exe.parent


def test_frontend_stays_next_to_the_code_even_when_frozen(tmp_path, monkeypatch):
    # the frontend is program code: it must NOT follow the data to the exe folder
    assert config.web_dir() == config.PACKAGE_ROOT / "web"
    _freeze(monkeypatch, tmp_path / "app" / "LiteratureHub.exe")
    assert config.web_dir() == config.PACKAGE_ROOT / "web"
    assert (config.web_dir() / "app.js").is_file()


def test_frozen_first_use_copies_the_bundled_template_next_to_the_exe(tmp_path,
                                                                     monkeypatch):
    exe = tmp_path / "app" / "LiteratureHub.exe"
    _freeze(monkeypatch, exe)
    cfg = config.Config.load()
    local = exe.parent / "config" / "config.local.json"
    assert json.loads(local.read_text(encoding="utf-8")) == json.loads(
        (config.PACKAGE_ROOT / "config" / "config.example.json")
        .read_text(encoding="utf-8"))
    assert cfg.root == exe.parent.resolve()
    assert cfg.db_path() == exe.parent.resolve() / cfg.get("database.path")


def test_frozen_later_starts_keep_the_edited_config(tmp_path, monkeypatch):
    exe = tmp_path / "app" / "LiteratureHub.exe"
    _freeze(monkeypatch, exe)
    (exe.parent / "config").mkdir(parents=True)
    (exe.parent / "config" / "config.local.json").write_text(
        '{"app": {"port": 8799}}', encoding="utf-8")
    assert config.Config.load().get("app.port") == 8799
    assert json.loads((exe.parent / "config" / "config.local.json")
                      .read_text(encoding="utf-8")) == {"app": {"port": 8799}}


def test_an_explicit_root_is_never_redirected(tmp_path, monkeypatch):
    # Config.load(some_dir) is how tools aim at another library: the caller's
    # choice wins, frozen or not
    _freeze(monkeypatch, tmp_path / "app" / "LiteratureHub.exe")
    other = tmp_path / "elsewhere"
    assert config.Config.load(other).root == other.resolve()


# ---- start.bat step 0: no shell proxy ---------------------------------------

def test_shell_proxy_variables_are_dropped(monkeypatch):
    for name in desktop._PROXY_VARS:
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "localhost")
    cleared = desktop._drop_proxy_env()
    # Windows env names are case-insensitive (os.environ keeps them upper-cased),
    # so the six spellings collapse into three there - the effect is what counts
    assert cleared and set(cleared) <= set(desktop._PROXY_VARS)
    assert all(os.environ.get(name) is None for name in desktop._PROXY_VARS)
    assert os.environ["NO_PROXY"] == "localhost"      # not a proxy setting
    assert desktop._drop_proxy_env() == []


def test_loopback_probe_is_not_routed_through_a_proxy(monkeypatch):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # a dead proxy in the environment must not turn "running" into "off"
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        assert desktop.alive(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
        srv.server_close()
    assert not desktop.alive("http://127.0.0.1:9")


# ---- start.bat step 4 / step 5 ----------------------------------------------

def test_second_launch_only_opens_the_browser(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)             # main() chdirs into the data folder
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: True)
    opened = []
    monkeypatch.setattr(desktop.webbrowser, "open",
                        lambda url: opened.append(url))
    port = config.Config.load(tmp_path).get("app.port")

    # --ui browser / --ui none keep the old behaviour: open the page, open nothing
    assert desktop.main(["--ui", "browser"]) == 0
    assert opened == [f"http://127.0.0.1:{port}/"]
    assert desktop.main(["--no-browser"]) == 0
    assert desktop.main(["--ui", "none"]) == 0
    assert len(opened) == 1
    assert not (tmp_path / "data").exists()    # the database was never touched


def test_second_launch_attaches_the_app_window_by_default(tmp_path, monkeypatch):
    """app 窗口是默认界面(用户 2026-12-07 决定):服务已在运行时只开一个窗口附着上去,
    不拥有那个服务;命令行 --ui 或配置里的「启动后打开哪个界面」都能改。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: True)
    monkeypatch.setattr(desktop.webbrowser, "open", lambda url: pytest.fail("no browser"))
    attached = []
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda base, owns_service: attached.append((base, owns_service)) or (0, False))
    port = config.Config.load(tmp_path).get("app.port")

    assert desktop.main([]) == 0
    assert attached == [(f"http://127.0.0.1:{port}", False)]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(
        '{"app": {"ui": "browser"}}', encoding="utf-8")
    assert desktop.main(["--ui", "app"]) == 0              # the command line wins
    assert len(attached) == 2


def test_the_app_window_needs_pyside6_and_asks_before_using_the_browser(tmp_path, monkeypatch, capsys):
    """打不开 app 窗口时:说清原因,问用户这一次改不改用浏览器页面——没人回答
    (不是交互终端)才退回浏览器。这是用户的取舍,程序不替他定。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: False)
    monkeypatch.setattr(desktop, "bootstrap", lambda cfg: 0)
    monkeypatch.setattr(desktop, "_gui_available",
                        lambda: (False, "ModuleNotFoundError: No module named 'PySide6'"))
    opened = []
    monkeypatch.setattr(desktop.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(desktop, "_serve_in_thread", lambda *a: pytest.fail("no window, no thread"))
    monkeypatch.setattr(desktop, "_wait_for_service", lambda *a: True)
    monkeypatch.setattr(desktop, "open_app_window", lambda *a, **k: pytest.fail("no window"))
    # the browser fallback would start the real service: stand-ins, never lithub.main
    import types
    import uvicorn
    monkeypatch.setitem(sys.modules, "lithub.main", types.SimpleNamespace(app=object()))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: 0)

    class _Ready:                       # an opener whose service answers at once
        def open(self, url, timeout=2):
            return contextlib.nullcontext()
    monkeypatch.setattr(desktop, "_opener", lambda: _Ready())

    answers = iter(["n"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(desktop.sys.stdin, "isatty", lambda: True)
    assert desktop.main([]) == 1                        # the user said no: no browser either
    assert opened == [] and "打不开 app 窗口" in capsys.readouterr().out

    class _NoTty:
        def isatty(self):
            return False
    monkeypatch.setattr(desktop.sys, "stdin", _NoTty())
    assert desktop.main([]) == 0
    assert "改用浏览器页面打开" in capsys.readouterr().out
    for _ in range(100):                                # the browser opener runs in its own thread
        if len(opened) == 1:
            break
        time.sleep(0.05)
    assert len(opened) == 1                             # nobody to ask: the browser page, with a warning


def test_the_interface_setting_is_validated(tmp_path):
    sw = settings.builtin("app.ui")
    assert sw is not None and sw.restart and sw.default == "app"
    cfg = config.Config.load(tmp_path)
    assert desktop._ui_choice(cfg) == "app"
    assert desktop._ui_choice(cfg, "browser") == "browser"   # the command line wins
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(
        '{"app": {"ui": "浏览器"}}', encoding="utf-8")
    assert desktop._ui_choice(config.Config.load(tmp_path)) == "app"   # a bad value: the default


def test_selftest_reports_every_component(client, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)             # the data-folder probe writes here
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    import lithub.main as m
    pytest.importorskip("pymupdf")

    code = desktop.selftest(m.cfg)
    out = capsys.readouterr().out
    for label in ("sqlite", "pdf", "web", "app", "gui", "data", "browser", "port"):
        assert re.search(rf"^\s+{label}\s+(ok|FAIL|--)", out, re.M), out
    # the desktop line says what it found (PySide6 / Qt versions) - and what it had to put right
    # before Qt could be loaded, when anything had to be (never a bare "ok")
    assert re.search(r"^\s+gui\s+ok\s+PySide6 [\d.]+ / Qt [\d.]+", out, re.M), out
    # a runtime file that could not be put in the process is named, with its reason - never
    # silently skipped (the frozen bundle ships fewer of them, and their dependencies can be missing)
    from lithub.app import qtsetup
    monkeypatch.setattr(qtsetup, "_unloaded_runtime", [("msvcp140_1.dll", "[WinError 126] 找不到指定的模块。")])
    capsys.readouterr()
    assert desktop.selftest(m.cfg) == 0
    out = capsys.readouterr().out
    assert "先加载了 PySide6 自带的 VC++ 运行库" in out       # the part that went in is still counted
    assert "没能放进进程:msvcp140_1.dll([WinError 126] 找不到指定的模块。)" in out, out
    # the exit code follows what was reported - and nothing fails on this setup
    assert code == (1 if re.search(r"^\s+\S+\s+FAIL", out, re.M) else 0)
    assert code == 0, out


def test_selftest_in_a_fresh_process_survives_the_pdf_check(tmp_path):
    """The real order of `LiteratureHub.exe --selftest`, in a NEW process: PyMuPDF gets used (the
    pdf line) before Qt is ever imported (the gui line). On an Anaconda-based Python that order
    brought an old VC++ runtime into the process first, and importing Qt then died with an
    access violation (2026-12-08: exit code 0xC0000005, the report still sitting unflushed in the
    pipe). `import lithub` now puts PySide6's own runtime in first - this is the regression test
    for that, because inside the pytest process Qt is imported long before this file runs."""
    data = tmp_path / "data root"                # a space in the name, as real folders have
    (data / "config").mkdir(parents=True)
    with socket.socket() as s:                   # never the configured port: a real service may own it
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (data / "config" / "config.local.json").write_text(
        json.dumps({"app": {"port": port}}), encoding="utf-8")
    script = tmp_path / "fresh_selftest.py"
    script.write_text(textwrap.dedent('''
        import os, pathlib, sys
        root, project = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
        sys.path.insert(0, str(project))
        import lithub                          # the runtime preload happens here, before anything else
        import lithub.config as config
        config.default_root = lambda: root     # never the real data folder
        os.chdir(root)                         # as lithub.desktop.main does
        import lithub.desktop as desktop
        raise SystemExit(desktop.selftest(config.Config.load()))
    '''), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env["QT_QPA_PLATFORM"] = "offscreen"
    r = subprocess.run([sys.executable, str(script), str(data), str(config.PACKAGE_ROOT)],
                       capture_output=True, cwd=str(tmp_path), env=env, timeout=300)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, (f"exit code {r.returncode} (3221225477 = 0xC0000005, access violation)\n"
                               + out + r.stderr.decode("utf-8", "replace")[-1500:])
    assert "all checks passed" in out and re.search(r"^\s+gui\s+ok\s+PySide6 .*/ Qt ", out, re.M), out
    left = sorted(p.name for p in data.iterdir())
    assert left == ["config", "data"], left      # config, the database lithub.main opened - no probe file


def test_closing_the_window_waits_for_the_services_own_shutdown(tmp_path, monkeypatch, capsys):
    """POST /api/shutdown does not merely stop serving: it cancels the batches, closes the dedicated
    Chrome (1.5 s later) and then ends the process. The app window's close sends that request, so
    lithub.desktop has to wait for the sequence instead of returning at once (2026-12-08: returning
    0.3 s after the click cut it off, and a batch's browser window stayed open on the desktop)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: False)
    monkeypatch.setattr(desktop, "bootstrap", lambda cfg: 0)
    monkeypatch.setattr(desktop, "_gui_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "_wait_for_service", lambda *a: True)
    import types
    monkeypatch.setitem(sys.modules, "lithub.main", types.SimpleNamespace(app=object()))   # never the real one

    class Thread:
        """The server thread: it ends "the process" (stops being alive) `delay` seconds after it
        was started - that is the shutdown sequence finishing - or when the backstop joins it."""

        def __init__(self, delay):
            self.done = threading.Event()
            self.timer = threading.Timer(delay, self.done.set)
            self.timer.daemon = True
            self.timer.start()

        def is_alive(self):
            return not self.done.is_set()

        def join(self, timeout=None):
            if not self.done.is_set() and timeout == 8:      # the backstop: it stops when told to
                self.done.set()
            self.done.wait(timeout)
    made = {}

    def serve(app, host, port):
        made["server"] = types.SimpleNamespace(should_exit=False)
        made["thread"] = Thread(made["delay"])
        return made["server"], made["thread"]
    monkeypatch.setattr(desktop, "_serve_in_thread", serve)

    # the window said it asked the service to stop: wait for that to finish, never use the backstop
    made["delay"] = 0.8
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda base, owns_service: made.setdefault("asked", []).append((base, owns_service)) or (0, True))
    started = time.time()
    assert desktop.main([]) == 0
    assert made["asked"] == [(f"http://127.0.0.1:{config.Config.load(tmp_path).get('app.port')}", True)]
    assert time.time() - started >= 0.7 and not made["thread"].is_alive()
    assert made["server"].should_exit is False                 # the sequence ran to its own end
    assert "WARN" not in capsys.readouterr().out

    # the window closed WITHOUT asking (the request failed on the way): the backstop, at once
    made["delay"] = 60
    monkeypatch.setattr(desktop, "open_app_window", lambda base, owns_service: (3, False))
    started = time.time()
    assert desktop.main([]) == 3                              # the window's own exit code either way
    assert time.time() - started < 5 and made["server"].should_exit is True and not made["thread"].is_alive()
    assert "the window closed without stopping the service - stopping it now" in capsys.readouterr().out
    made["thread"].timer.cancel()                             # leave no timer thread behind either


def test_bootstrap_imports_the_default_root_once(tmp_path, papers_root):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(json.dumps(
        {"database": {"path": "lib.db"},
         "library": {"default_root": str(papers_root)}}), encoding="utf-8")
    cfg = config.Config.load(tmp_path)
    from lithub.db import Database

    assert desktop.bootstrap(cfg) == 0
    db = Database(tmp_path / "lib.db")
    try:
        assert db.stats()["papers"] == 3
        before = db.stats()
    finally:
        db.close()

    # a later start finds the papers and imports nothing again
    (papers_root / "2021_Pdf_only_paper_no_md" / "full.md").write_text(
        "added later", encoding="utf-8")
    assert desktop.bootstrap(cfg) == 0
    db = Database(tmp_path / "lib.db")
    try:
        assert db.stats() == before
    finally:
        db.close()
