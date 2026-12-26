"""Local discovery only touches the synthetic seed directories in these tests."""
import json
import time

import pytest

from lithub import cli
from lithub.core import catalog, libraries
from lithub.core.bootstrap import bootstrap
from lithub.migrations import create_v1_database


@pytest.fixture
def catalog_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    base = tmp_path / "locations"
    base.mkdir()
    monkeypatch.setattr(catalog, "locations", lambda: [(base, 4)])
    return base


def current(base, name):
    root = libraries.prepare(base / name, manage="copy")
    ctx = bootstrap(root)
    try:
        ctx.db.upsert_paper("synthetic/test", import_root="test")
    finally:
        ctx.close()
    return root


def legacy(base):
    root = base / "历史库"
    (root / "data").mkdir(parents=True)
    create_v1_database(root / "data/library5r.db")
    (root / "config").mkdir()
    (root / "config/config.local.json").write_text(
        json.dumps({"database": {"path": "data/library5r.db"}}), encoding="utf8")
    return root


def test_read_only_discovery_deduplicates_preserves_visits_and_skips_invalid(catalog_root):
    root = current(catalog_root, "现在使用")
    old = legacy(catalog_root)
    for name in ("坏库", "backups", "测试存档"):
        p = catalog_root / name / "data/library.db"
        p.parent.mkdir(parents=True)
        if name == "坏库":
            p.write_bytes(b"invalid")
        else:
            create_v1_database(p)
    (catalog_root / "测试存档/.lithub-ignore").touch()
    libraries.remember(root)
    snapshot = lambda: [(str(p), p.stat().st_mtime_ns, p.stat().st_size)
                        for p in sorted(catalog_root.rglob("*")) if p.is_file()]
    before = snapshot()
    rows = catalog.discover()
    assert [r["root"] for r in rows] == [str(root), str(old)]
    assert rows[0]["papers"] == 1 and rows[0]["selected"] and not rows[0]["legacy"]
    assert rows[1]["legacy"] and rows[1]["papers"] == 0
    assert all(not r["last_opened"] and r["modified"] for r in rows)
    catalog.note_opened(root)
    libraries.forget_selection()
    assert catalog.discover()[0]["last_opened"]
    assert libraries.selected() is None and before == snapshot()


def test_auto_open_only_explicit_and_cli_scope(catalog_root, capsys):
    root = current(catalog_root, "库")
    legacy(catalog_root)
    libraries.remember(root)
    assert not libraries.auto_open(root)
    cfg = libraries.profile(root) / "config/config.local.json"
    cfg.write_text('{"app":{"open_last_library":true}}', encoding="utf8")
    assert libraries.auto_open(root)
    assert not libraries.auto_open(root.parent)
    capsys.readouterr()
    assert cli.main(["libraries", "--data-root", str(root), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1 and data["libraries"][0]["papers"] == 1


def test_scan_cancellation_and_reparse_guard(catalog_root, monkeypatch):
    current(catalog_root, "库")
    assert catalog.discover(stopped=lambda: True) == []
    monkeypatch.setattr(catalog, "_local", lambda p: False)
    assert catalog.discover() == []


def test_picker_legacy_does_not_open_in_place_and_modern_click_opens(catalog_root, monkeypatch):
    from lithub.app import qtsetup
    qtsetup.ensure()
    from lithub.app.ui import welcome, workers
    app = welcome.application()
    workers.reopen_bridge()
    root = current(catalog_root, "我的库")
    old = legacy(catalog_root)
    libraries.remember(root)
    win = welcome.Welcome(catalog_root / "new")
    plans = []
    monkeypatch.setattr(win, "plan_copy", lambda s, t: plans.append((s, t)))

    def wait(until):
        end = time.monotonic() + 12
        while not until() and time.monotonic() < end:
            app.processEvents()
            time.sleep(.005)
        app.processEvents()
        assert until()

    try:
        win.show_libraries()
        win.resize(815, 545)
        win.show()
        wait(lambda: win.picker.refresh.isEnabled())
        assert not win.form.isVisible() and not win.go.isVisible()
        rows = win.picker.rows
        assert len(rows) == 2 and rows[0].path.text() and rows[0].title.text()
        rows[1].click()
        assert plans[0][0] == old and plans[0][1] != old and not plans[0][1].exists()
        assert win.root is None
        win.picker.refresh.click()
        wait(lambda: win.picker.refresh.isEnabled())
        win.picker.rows[0].click()
        wait(lambda: not win.busy)
        assert win.root == root and win.result() == 1
    finally:
        win.close()
