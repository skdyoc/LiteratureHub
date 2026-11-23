"""Desktop entry point (python -m lithub.desktop / the frozen exe): where the
user's data lives, and the start-up order start.bat established.

These tests never touch the real data folder: the frozen ones point
sys.executable at tmp_path, the rest build a throw-away config.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import sys
import threading

import pytest

from lithub import config, desktop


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

    assert desktop.main([]) == 0
    assert opened == [f"http://127.0.0.1:{port}/"]
    assert desktop.main(["--no-browser"]) == 0
    assert len(opened) == 1
    assert not (tmp_path / "data").exists()    # the database was never touched


def test_selftest_reports_every_component(client, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)             # the data-folder probe writes here
    monkeypatch.setattr(config, "default_root", lambda: tmp_path)
    import lithub.main as m
    pytest.importorskip("pymupdf")

    code = desktop.selftest(m.cfg)
    out = capsys.readouterr().out
    for label in ("sqlite", "pdf", "web", "app", "data", "browser", "port"):
        assert re.search(rf"^\s+{label}\s+(ok|FAIL)", out, re.M), out
    # the exit code follows what was reported - and nothing fails on this setup
    assert code == (1 if re.search(r"^\s+\S+\s+FAIL", out, re.M) else 0)
    assert code == 0, out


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
