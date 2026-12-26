"""Desktop entry point (python -m lithub.desktop / the frozen exe): where the
user's data lives, and the start-up order start.bat established.

These tests never touch the real data folder: the frozen ones point
sys.executable at tmp_path, the rest build a throw-away config and a fake
bootstrap context.  HTML frontend removed in 2.0-b1: --ui only accepts
app|none, --no-browser means serve-only, missing PySide6 has no fallback.
"""
from __future__ import annotations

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
import types

import pytest

from lithub import config, desktop


def _freeze(monkeypatch, exe) -> None:
    """Pretend to be a PyInstaller build whose exe sits at `exe`."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(exe.parent / "_internal"),
                        raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))


def _fake_ctx(cfg, *, token="tok"):
    class _Owner:
        def token(self, role):
            return token

    class _Ctx:
        def __init__(self):
            self.cfg = cfg
            self.db = object()
            self.owner = _Owner()
            self.closed = 0
            self.lock = None

        def close(self):
            self.closed += 1
    return _Ctx()


# ---- where things live ------------------------------------------------------

def test_from_source_the_data_root_is_the_project_folder():
    assert not config.frozen()
    assert config.default_root() == config.PACKAGE_ROOT


def test_frozen_data_root_is_the_exe_folder(tmp_path, monkeypatch):
    exe = tmp_path / "app" / "LiteratureHub.exe"
    _freeze(monkeypatch, exe)
    assert config.frozen()
    assert config.default_root() == exe.parent


def test_desktop_data_root_flag_uses_isolated_root(tmp_path, monkeypatch, capsys):
    from lithub.core import bootstrap as core_boot
    root = tmp_path / "isolated-desktop-root"
    root.mkdir()
    calls = {}

    class StopStartup(Exception):
        pass

    def fake_bootstrap(root_arg=None, **kw):
        calls["root"] = root_arg
        calls["kw"] = kw
        raise StopStartup("stop after bootstrap")

    monkeypatch.setattr(core_boot, "bootstrap", fake_bootstrap)
    monkeypatch.setattr(desktop, "alive", lambda base: False)
    monkeypatch.setattr(desktop, "_drop_proxy_env", lambda: [])
    old_cwd = os.getcwd()
    try:
        rc = desktop.main(["--data-root", str(root), "--ui", "none"])
    finally:
        os.chdir(old_cwd)
    captured = capsys.readouterr()
    assert rc == 1 and "启动失败" in captured.err
    assert "data folder :" in captured.out
    assert str(root.resolve()) in captured.out
    assert calls["root"] == root.resolve()
    assert calls["kw"]["mode"] == "write"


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
    # the removed HTML frontend/interface switches are not part of the config
    assert cfg.get("app.open_last_library") is False
    assert set(cfg.get("app") or {}) <= {
        "host", "port", "manage_files", "pdf_reader", "open_last_library",
        "_comment_manage", "_comment_pdf_reader"}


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
    _freeze(monkeypatch, tmp_path / "app" / "LiteratureHub.exe")
    other = tmp_path / "elsewhere"
    assert config.Config.load(other).root == other.resolve()


# ---- start.bat step 0: no shell proxy ---------------------------------------

def test_shell_proxy_variables_are_dropped(monkeypatch):
    for name in desktop._PROXY_VARS:
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "localhost")
    cleared = desktop._drop_proxy_env()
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
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        assert desktop.alive(f"http://127.0.0.1:{srv.server_port}")
    finally:
        srv.shutdown()
        srv.server_close()
    assert not desktop.alive("http://127.0.0.1:9")


# ---- start.bat step 4 / step 5 ----------------------------------------------

def test_serve_only_second_launch_returns_zero_and_opens_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: True)
    monkeypatch.setattr(desktop, "_service_identity_matches",
                        lambda base, root: True)
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda *a, **k: pytest.fail("serve-only must not open a window"))

    assert desktop.main(["--no-browser"]) == 0
    assert desktop.main(["--ui", "none"]) == 0
    captured = capsys.readouterr().out
    assert captured.count("already running") == 2
    assert not (tmp_path / "data").exists()    # the data folder was never touched


def test_second_launch_attaches_the_app_window_by_default(tmp_path, monkeypatch):
    """app 窗口是唯一界面:服务已在运行时只开一个窗口附着上去,不拥有那个服务。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: True)
    monkeypatch.setattr(desktop, "_service_identity_matches",
                        lambda base, root: True)
    monkeypatch.setattr(desktop, "_load_desktop_token", lambda root: "tok")
    attached = []
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda base, owns_service, token=None, root=None:
                        attached.append((base, owns_service, token)) or (0, False))
    port = config.Config.load(tmp_path, write_local=False).get("app.port")

    assert desktop.main([]) == 0
    assert attached == [(f"http://127.0.0.1:{port}", False, "tok")]
    attached.clear()
    assert desktop.main(["--ui", "app"]) == 0
    assert attached == [(f"http://127.0.0.1:{port}", False, "tok")]


def test_html_ui_argument_is_rejected_with_a_clear_message(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    assert desktop.main(["--ui", "browser"]) == 2
    err = capsys.readouterr().err
    assert "HTML 前端已移除" in err and "--ui none" in err
    assert desktop.main(["--ui", "bogus"]) == 2
    assert not (tmp_path / "data").exists()


def test_the_app_window_needs_pyside6_and_never_falls_back_to_a_browser(tmp_path, monkeypatch, capsys):
    """缺 PySide6:说清原因与修复办法,退出码 1;HTML 页面已移除,不再询问也不回退浏览器。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: False)
    cfg = config.Config.load(tmp_path, write_local=False)
    fake_ctx = _fake_ctx(cfg)
    import lithub.core.bootstrap as core_boot
    monkeypatch.setattr(core_boot, "bootstrap", lambda *a, **k: fake_ctx)
    monkeypatch.setattr(desktop, "bootstrap", lambda cfg, ctx=None: 0)
    monkeypatch.setattr(desktop, "_gui_available",
                        lambda: (False, "ModuleNotFoundError: No module named 'PySide6'"))
    monkeypatch.setattr(desktop, "_serve_in_thread", lambda *a: pytest.fail("no window, no server"))
    monkeypatch.setattr(desktop, "open_app_window", lambda *a, **k: pytest.fail("no window"))
    monkeypatch.setattr("builtins.input",
                        lambda *a, **k: pytest.fail("must not ask to use a browser"))
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(isatty=lambda: False))

    assert desktop.main([]) == 1
    out = capsys.readouterr()
    assert "打不开 app 窗口" in out.err
    assert "HTML 前端已移除" in out.err
    assert "pip install -r requirements.txt" in out.err
    assert fake_ctx.closed >= 1               # context/lock released on failure


def test_selftest_reports_every_component(client, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import lithub.main as m
    pytest.importorskip("pymupdf")

    code = desktop.selftest(m.cfg)
    out = capsys.readouterr().out
    for label in ("sqlite", "pdf", "api", "gui", "data", "browser", "port"):
        assert re.search(rf"^\s+{label}\s+(ok|FAIL|--)", out, re.M), out
    assert not re.search(r"^\s+app\s", out, re.M)       # removed frontend check
    assert re.search(r"^\s+gui\s+ok\s+PySide6 [\d.]+ / Qt [\d.]+", out, re.M), out
    from lithub.app import qtsetup
    monkeypatch.setattr(qtsetup, "_unloaded_runtime",
                        [("msvcp140_1.dll", "[WinError 126] 找不到指定的模块。")])
    capsys.readouterr()
    assert desktop.selftest(m.cfg) == 0
    out = capsys.readouterr().out
    assert "先加载了 PySide6 自带的 VC++ 运行库" in out
    assert "没能放进进程:msvcp140_1.dll([WinError 126] 找不到指定的模块。)" in out, out
    assert code == 0, out


def test_selftest_in_a_fresh_process_survives_the_pdf_check(tmp_path):
    """The real order of `LiteratureHub.exe --selftest`, in a NEW process: PyMuPDF gets used (the
    pdf line) before Qt is ever imported (the gui line); `import lithub` preloads PySide6's own
    runtime first.  Must not create data/ or a lock file - only config/ is expected."""
    data = tmp_path / "data root"
    (data / "config").mkdir(parents=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (data / "config" / "config.local.json").write_text(
        json.dumps({"app": {"port": port}}), encoding="utf-8")
    script = tmp_path / "fresh_selftest.py"
    script.write_text(textwrap.dedent('''
        import os, pathlib, sys
        root, project = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
        sys.path.insert(0, str(project))
        import lithub
        import lithub.config as config
        config.default_root = lambda: root
        os.chdir(root)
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
    assert left == ["config"], left


def test_closing_the_window_waits_for_the_services_own_shutdown(tmp_path, monkeypatch, capsys):
    """POST /api/shutdown stops serving, cancels batches, closes dedicated Chrome and exits.
    The app window's close sends that request, so desktop waits for the sequence and always
    closes the context (DB + write lock)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    monkeypatch.setattr(desktop, "alive", lambda base: False)
    monkeypatch.setattr(desktop, "bootstrap", lambda cfg, ctx=None: 0)
    monkeypatch.setattr(desktop, "_gui_available", lambda: (True, ""))
    monkeypatch.setattr(desktop, "_wait_for_service", lambda *a: True)
    monkeypatch.setattr(desktop, "_service_identity_matches", lambda base, root: True)
    cfg = config.Config.load(tmp_path, write_local=False)
    ctx = _fake_ctx(cfg)
    import lithub.core.bootstrap as core_boot
    monkeypatch.setattr(core_boot, "bootstrap", lambda *a, **k: ctx)
    monkeypatch.setitem(sys.modules, "lithub.main", types.SimpleNamespace(app=object()))

    class Thread:
        def __init__(self, delay):
            self.done = threading.Event()
            self.timer = threading.Timer(delay, self.done.set)
            self.timer.daemon = True
            self.timer.start()

        def is_alive(self):
            return not self.done.is_set()

        def join(self, timeout=None):
            if not self.done.is_set() and timeout == 8:
                self.done.set()
            self.done.wait(timeout)
    made = {}

    def serve(app, host, port):
        made["server"] = types.SimpleNamespace(should_exit=False)
        made["thread"] = Thread(made["delay"])
        return made["server"], made["thread"]
    monkeypatch.setattr(desktop, "_serve_in_thread", serve)

    made["delay"] = 0.8
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda base, owns_service, token=None, root=None:
                        made.setdefault("asked", []).append((base, owns_service, token)) or (0, True))
    started = time.time()
    assert desktop.main([]) == 0
    port = cfg.get("app.port")
    assert made["asked"] == [(f"http://127.0.0.1:{port}", True, "tok")]
    assert time.time() - started >= 0.7 and not made["thread"].is_alive()
    assert made["server"].should_exit is False
    assert "WARN" not in capsys.readouterr().out
    assert ctx.closed == 1

    made["delay"] = 60
    ctx2 = _fake_ctx(cfg)
    monkeypatch.setattr(core_boot, "bootstrap", lambda *a, **k: ctx2)
    monkeypatch.setattr(desktop, "open_app_window",
                        lambda base, owns_service, token=None, root=None: (3, False))
    started = time.time()
    assert desktop.main([]) == 3
    assert time.time() - started < 5 and made["server"].should_exit is True and not made["thread"].is_alive()
    assert "the window closed without stopping the service - stopping it now" in capsys.readouterr().out
    assert ctx2.closed == 1
    made["thread"].timer.cancel()


def test_bootstrap_imports_the_default_root_once(tmp_path, papers_root):
    from conftest import open_test_db

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(json.dumps(
        {"database": {"path": "lib.db"},
         "library": {"default_root": str(papers_root)}}), encoding="utf-8")
    cfg = config.Config.load(tmp_path)

    assert desktop.bootstrap(cfg) == 0
    db = open_test_db(tmp_path / "lib.db", root=tmp_path)
    try:
        assert db.stats()["papers"] == 3
        before = db.stats()
    finally:
        db.close()

    (papers_root / "2021_Pdf_only_paper_no_md" / "full.md").write_text(
        "added later", encoding="utf-8")
    assert desktop.bootstrap(cfg) == 0
    db = open_test_db(tmp_path / "lib.db", root=tmp_path)
    try:
        assert db.stats() == before
    finally:
        db.close()
