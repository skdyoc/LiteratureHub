"""换机导出只使用临时库。"""
from pathlib import Path
import shutil

import pytest

from lithub import maintenance
from lithub.asset_store import AssetStore
from lithub.core import libraries
from lithub.core.bootstrap import bootstrap
from lithub.services.portable import export_portable


@pytest.fixture
def source(tmp_path):
    ctx = bootstrap(tmp_path / "旧库")
    try:
        pid = ctx.db.upsert_paper("demo")[0]
        ctx.db.reindex_metadata(pid)
        file = tmp_path / "外部.pdf"
        file.write_bytes(b"%PDF-1.4\n" + b"z" * 2000 + b"%%EOF")
        store = AssetStore(ctx.cfg, ctx.db)
        store.observe_file(paper_id=pid, kind="pdf", path=file, rel_path=file.name,
                           idempotency_key="observe", refresh_status=False)
        store.md_reconvert(paper_id=pid, idempotency_key="markdown",
                           md_text="portable text\n![fig](images/fig.png)",
                           images={"images/fig.png": b"image"})
        yield ctx, file, tmp_path / "新库"
    finally:
        ctx.close()


def test_readonly_export_survives_move_without_source_or_credentials(source):
    ctx, file, target = source
    old = ctx.cfg.root
    cookies = old / "data/chrome-profile/Cookies"
    cookies.parent.mkdir(exist_ok=True)
    cookies.write_text("session")
    original = file.read_bytes()
    hashes = [r[0] for r in ctx.db._conn.execute("SELECT token_hash FROM api_clients")]
    assert hashes
    ctx.close()
    ctx = bootstrap(old, mode="read")
    try:
        preview = export_portable(ctx.db, target, cfg=ctx.cfg)
        assert preview["ok"] and preview["external"] == 1 and not target.exists(), preview["errors"]
        result = export_portable(ctx.db, target, cfg=ctx.cfg, dry_run=False, plan_id=preview["plan_id"])
        assert result["ok"] and result["verified"], result["errors"]
        assert file.read_bytes() == original and cookies.read_text() == "session"
        assert ctx.db.get_file(1, "pdf")["path"] == str(file)
    finally:
        ctx.close()
    moved = target.rename(target.with_name("再移动"))
    old.rename(old.with_name("断开"))
    file.rename(file.with_suffix(".offline"))
    assert libraries.inspect_library(moved, integrity=True)["ok"]
    assert set(p.name for p in moved.iterdir()) == {"library.json", "data"}
    assert not (moved / "data/chrome-profile").exists()
    db = moved / "data/library.db"
    data = db.read_bytes()
    assert not any(h.encode() in data for h in hashes)
    assert maintenance.verify_library(db, root=moved)["ok"]
    ctx = bootstrap(moved)
    try:
        store = AssetStore(ctx.cfg, ctx.db)
        for asset in ctx.db._conn.execute("SELECT * FROM assets"):
            assert not Path(asset["origin_path"]).is_absolute()
            path = store.resolve_asset_path(asset)
            assert path.is_relative_to(moved)
            if asset["kind"] == "pdf":
                assert path.read_bytes() == original
        assert ctx.db._conn.execute("SELECT count(*) FROM api_clients").fetchone()[0] == 2
    finally:
        ctx.close()


def test_refuse_overlap_dirty_stale_and_conflict(source):
    ctx, file, target = source
    target.mkdir()
    assert not export_portable(ctx.db, ctx.cfg.root / "nested")["ok"]
    preview = export_portable(ctx.db, target)
    assert preview["ok"]
    args = dict(dry_run=False, plan_id=preview["plan_id"])
    assert not export_portable(ctx.db, target, dry_run=False)["ok"]
    assert export_portable(ctx.db, target.with_name("另一个"), **args)["code"] == "STALE_PLAN"
    marker = target / "existing"
    marker.write_text("keep")
    assert not export_portable(ctx.db, target, **args)["ok"]
    assert marker.read_text() == "keep"
    marker.unlink()
    file.write_bytes(b"!" * file.stat().st_size)
    assert export_portable(ctx.db, target, **args)["code"] == "ASSET_CONFLICT"
    file.unlink()
    assert not export_portable(ctx.db, target)["ok"]
    assert not list(target.iterdir())


def test_corrupt_copy_is_never_published(source, monkeypatch):
    ctx, file, target = source
    token = export_portable(ctx.db, target)["plan_id"]
    def corrupt(src, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        dest.write_bytes(b"bad")
    monkeypatch.setattr(maintenance, "_copy_file", corrupt)
    report = export_portable(ctx.db, target, dry_run=False, plan_id=token)
    assert not report["ok"] and not target.exists() and file.exists()
    assert not list(target.parent.glob(".lithub-export-*"))


def test_cli_preview_apply(source, capsys):
    import json
    from lithub import cli
    ctx, _, target = source
    args = ["portable", "--target", str(target), "--data-root", str(ctx.cfg.root), "--json"]
    ctx.close()
    capsys.readouterr()
    assert cli.main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert not target.exists() and plan["plan_id"]
    assert cli.main([*args, "--apply", "--plan-id", plan["plan_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["verified"]


def test_owner_api_requires_preview(client, tmp_path_factory):
    url = "/api/v1/library/portable"
    target = tmp_path_factory.mktemp("portable-owner") / "copy"
    args = dict(target=str(target), dry_run=False)
    assert client.post(url, json=args).status_code == 409
    preview = client.post(url, json=dict(args, dry_run=True)).json()
    assert preview["ok"] and not target.exists(), preview["errors"]
    out = client.post(url, json=dict(args, plan_id=preview["plan_id"])).json()
    assert out["verified"] and (target / "data/library.db").is_file(), out


@pytest.mark.parametrize("accept", [False, True])
def test_desktop_requires_explicit_confirmation(tmp_path, monkeypatch, accept):
    from lithub.app import qtsetup
    qtsetup.ensure()
    from PySide6 import QtWidgets as W
    from lithub.app.ui.library_actions import LibraryActions

    target = str(tmp_path / "新库")
    calls = []

    class Api:
        def post(self, path, data, **kwargs):
            assert path == "/api/v1/library/portable"
            calls.append(data)
            return dict(ok=True, verified=not data["dry_run"], planned=3, external=1,
                        bytes=2048, plan_id="p", target=target)

    def choose(box):
        assert box.defaultButton().text() == "取消"
        assert "外部引用" in box.informativeText()
        label = "确认导出" if accept else "取消"
        next(b for b in box.buttons() if b.text() == label).click()

    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr(W.QFileDialog, "getExistingDirectory", lambda *a: target)
    monkeypatch.setattr(W.QMessageBox, "exec", choose)
    monkeypatch.setattr(LibraryActions, "reload", lambda self: None)
    monkeypatch.setattr(LibraryActions, "run", lambda self, fn, done, **kw: done(fn()))
    panel = LibraryActions(Api())
    panel.portable()
    panel.close()
    assert calls[0] == dict(target=target, dry_run=True, plan_id="")
    assert len(calls) == (2 if accept else 1)
    if accept:
        assert calls[1] == dict(target=target, dry_run=False, plan_id="p")


def test_relative_origin_uses_library_root_and_supports_windows_long_paths(source, monkeypatch):
    from lithub import pathnorm
    ctx, file, target = source
    relative = Path("附件") / ("long" * 30) / ("long" * 30) / "论文.pdf"
    destination = pathnorm.maybe_long_path(ctx.cfg.root / relative)
    destination.parent.mkdir(parents=True)
    shutil.copyfile(file, destination)
    with ctx.db.tx() as c:
        c.execute("UPDATE assets SET origin_path=?,storage_rel=NULL WHERE kind='pdf'",
                  (str(relative),))
    monkeypatch.chdir(file.parent)
    preview = export_portable(ctx.db, target, cfg=ctx.cfg)
    assert preview["ok"], preview["errors"]
    result = export_portable(ctx.db, target, cfg=ctx.cfg, dry_run=False, plan_id=preview["plan_id"])
    assert result["verified"], result["errors"]


def test_registered_browser_data_is_refused(source):
    ctx, file, target = source
    cookie = ctx.cfg.root / "data/chrome-profile/Cookies"
    cookie.parent.mkdir(exist_ok=True)
    shutil.copyfile(file, cookie)
    with ctx.db.tx() as c:
        c.execute("UPDATE assets SET origin_path=?,storage_rel=NULL WHERE kind='pdf'",
                  (str(cookie),))
    report = export_portable(ctx.db, target, cfg=ctx.cfg)
    assert not report["ok"] and "浏览器" in report["errors"][0]["message"]
