"""Integration coverage for v2 external links and portable legacy paths."""
import hashlib
import json
from pathlib import Path
import shutil
import threading

from conftest import open_test_db
from lithub import cli
from lithub.asset_store import AssetStore
from lithub.core.bootstrap import bootstrap
from lithub.migrations import create_v1_database, recovery
from lithub.services import external_links as links


def attach(cfg, db, root, name):
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"%PDF-1.4 " + name.encode() + b"X" * 2000 + b"%%EOF")
    pid = db.upsert_paper(name)[0]
    asset = AssetStore(cfg, db).observe_file(
        paper_id=pid, kind="pdf", path=path, rel_path=name,
        idempotency_key=name, refresh_status=False)
    return path, asset["asset_id"], pid


def test_list_never_touches_a_drive_and_check_releases_lock(client, tmp_path, monkeypatch):
    from lithub import main
    db = main.db
    f, aid, _ = attach(main.cfg, db, tmp_path / "src", "a.pdf")
    original = links._verify
    def forbidden(*args):
        raise AssertionError("unexpected probe")
    monkeypatch.setattr(links, "_verify", forbidden)
    data = client.get("/api/v1/library/external?probe=false").json()
    assert data["unchecked"] == 1 and data["items"][0]["exists"] is None
    checked = []
    def verify(*args):
        def read():
            checked.append(db.stats()["papers"])
        t = threading.Thread(target=read)
        t.start()
        t.join(2)
        assert not t.is_alive()
        return original(*args)
    monkeypatch.setattr(links, "_verify", verify)
    f.write_bytes(b"!" * f.stat().st_size)
    url = "/api/v1/library/external/check"
    report = client.post(url, json={"asset_ids": [aid]}).json()
    assert report["changed"] == 1 and not report["available"] and checked
    f.unlink()
    assert client.post(url, json={}).json()["missing"] == 1
    assert client.post(url, json={"asset_ids": []}).json()["total"] == 0
    assert client.post(url, json={"asset_ids": ["nonexistent"]}).status_code == 409


def test_relocate_preview_recheck_scope_opt_in_and_rollback(client, tmp_path, monkeypatch):
    from lithub import main
    old, dest = tmp_path / "old", tmp_path / "new"
    dest.mkdir()
    f, aid, pid = attach(main.cfg, main.db, old, "a.pdf")
    g, bid, _ = attach(main.cfg, main.db, old, "b.pdf")
    original = f.read_bytes()
    f.rename(dest / f.name)
    (dest / g.name).write_bytes(b"!" * g.stat().st_size)
    url = "/api/v1/library/relocate"
    args = {"old_root": str(old), "new_root": str(dest)}
    preview = client.post(url, json=args).json()
    assert not preview["ok"] and preview["skipped"] == 1
    assert client.post(url, json=dict(args, dry_run=False)).status_code == 409
    args.update(verified_only=True)
    preview = client.post(url, json=args).json()
    assert preview["ok"] and preview["planned"] == 1
    write = dict(args, dry_run=False, plan_id=preview["plan_id"])
    assert not client.post(url, json=dict(write, asset_ids=[aid])).json()["ok"]
    shutil.copyfile(g, dest / g.name)
    assert client.post(url, json=write).json()["code"] == "STALE_PLAN"
    args.update(verified_only=False)
    write = dict(args, dry_run=False, plan_id=client.post(url, json=args).json()["plan_id"])
    def interrupted(*args, **kwargs):
        raise OSError("injected origin error")
    with monkeypatch.context() as m:
        m.setattr(AssetStore, "_add_origin", interrupted)
        assert not client.post(url, json=write).json()["ok"]
    assert main.db.get_file(pid, "pdf")["path"] == str(f)
    (dest / g.name).unlink()
    args.update(verified_only=True)
    write = dict(args, dry_run=False, plan_id=client.post(url, json=args).json()["plan_id"])
    out = client.post(url, json=write).json()
    assert out["ok"] and out["relocated"] == out["skipped"] == 1
    assert client.get(f"/api/v1/papers/{pid}/pdf").content == original
    assert main.db.get_file(pid, "pdf")["path"] == str(dest / f.name)
    assert g.exists() and not f.exists()


def test_cli_links_without_gui(tmp_path, capsys):
    root = tmp_path / "library"
    ctx = bootstrap(root)
    try:
        f, aid, pid = attach(ctx.cfg, ctx.db, tmp_path / "old", "doc.pdf")
    finally:
        ctx.close()
    def run(*args):
        assert cli.main(["links", *args, "--data-root", str(root), "--json"]) == 0
        return json.loads(capsys.readouterr().out)
    assert run("list")["unchecked"] == 1
    assert run("check", "--asset-id", aid)["available"] == 1
    dest = tmp_path / "new"
    dest.mkdir()
    f.rename(dest / f.name)
    args = ("relocate", "--old-root", str(f.parent), "--new-root", str(dest))
    preview = run(*args)
    assert preview["dry_run"] and not preview["relocated"]
    assert run(*args, "--apply", "--plan-id", preview["plan_id"])["relocated"] == 1
    assert run("check")["available"] == 1


def test_relative_managed_recovery_and_migrated_path(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "home"))
    source, target = tmp_path / "old", tmp_path / "copy"
    file = source / "data/library/a.pdf"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"example")
    db = open_test_db(create_v1_database(source / "data/library.db"))
    try:
        paper = db.upsert_paper("old")[0]
        db.upsert_file(paper, "pdf", Path("data/library/a.pdf"), "a.pdf",
                       hashlib.sha256(file.read_bytes()).hexdigest(), 7, "2026")
    finally:
        db.close()
    plan = recovery.recover_copy(source, target)
    assert plan["ok"] and plan["managed_files"] == 1 and not plan["external"], plan
    assert recovery.recover_copy(source, target, apply=True, plan_id=plan["plan_id"])["ok"]
    assert (target / "data/library/a.pdf").read_bytes() == file.read_bytes()
    ctx = bootstrap(target)
    try:
        assert not links.external_assets(ctx.db, cfg=ctx.cfg, probe=False)["total"]
    finally:
        ctx.close()
