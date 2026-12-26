"""2.0-a.2 index state machine tests (temporary databases only)."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from lithub import indexing
from lithub.asset_store import AssetStore
from lithub.config import Config


@pytest.fixture()
def env(tmp_path, db):
    cfg = Config.load(tmp_path)
    return cfg, db, AssetStore(cfg, db)


def _paper(db, folder="p1"):
    pid, _ = db.upsert_paper(folder, import_root="test")
    return pid


def _pis(db, pid):
    row = db._conn.execute(
        "SELECT * FROM paper_index_status WHERE paper_id=?", (pid,)).fetchone()
    return dict(row) if row else None


def _ais(db, asset_id):
    row = db._conn.execute(
        "SELECT * FROM asset_index_state WHERE asset_id=?", (asset_id,)).fetchone()
    return dict(row) if row else None


def _body(db, pid):
    row = db._conn.execute(
        "SELECT md_body FROM papers_fts WHERE papers_id=?", (pid,)).fetchone()
    return row[0] if row else ""


# ------------------------------------------------- metadata vs body split

def test_metadata_edit_preserves_body_and_failure_keeps_old_fts(env, monkeypatch):
    cfg, db, store = env
    pid = _paper(db, "meta")
    res = store.md_reconvert(
        paper_id=pid, idempotency_key="md-1",
        md_text="# Initial title\n\nuniqueBodyMarker alpha")
    db.reindex_fts(pid)
    st = _pis(db, pid)
    assert st["metadata_status"] == "indexed"
    assert st["body_status"] == "indexed"
    body_before = _body(db, pid)
    assert "uniqueBodyMarker" in body_before
    # asset state is indexed and matches the asset sha
    ais = _ais(db, res["asset_id"])
    sha = db._conn.execute(
        "SELECT sha256 FROM assets WHERE asset_id=?", (res["asset_id"],)).fetchone()[0]
    assert ais["state"] == "indexed" and ais["indexed_sha256"] == sha

    # metadata edit only marks metadata stale; body FTS + body_status untouched
    assert db.set_field(pid, "title", "New metadata title", "manual", 1.0)
    assert db.set_field(pid, "year", 2024, "manual", 1.0)
    st = _pis(db, pid)
    assert st["metadata_status"] == "stale"
    assert st["body_status"] == "indexed"
    assert _body(db, pid) == body_before
    assert db.search("uniqueBodyMarker") == [pid]

    # metadata reindex refreshes metadata, keeps body + body_status
    db.reindex_fts(pid)
    st = _pis(db, pid)
    assert st["metadata_status"] == "indexed"
    assert st["body_status"] == "indexed"
    assert _body(db, pid) == body_before
    assert pid in db.search("New")
    assert pid in db.search("uniqueBodyMarker")

    # non-FTS field edits do not mark metadata stale
    db.set_field(pid, "volume", "12", "manual", 1.0)
    assert _pis(db, pid)["metadata_status"] == "indexed"

    # failure during metadata reindex keeps old FTS row and records error
    assert db.set_field(pid, "title", "Failed title edit", "manual", 1.0)
    assert _pis(db, pid)["metadata_status"] == "stale"
    real = indexing.reindex_metadata_in_tx

    def boom(c, paper_id, **kw):
        raise RuntimeError("injected metadata failure")
    monkeypatch.setattr(indexing, "reindex_metadata_in_tx", boom)
    with pytest.raises(RuntimeError):
        db.reindex_metadata(pid)
    monkeypatch.setattr(indexing, "reindex_metadata_in_tx", real)
    st = _pis(db, pid)
    assert st["metadata_status"] == "error"
    assert "injected metadata failure" in st["metadata_error"]
    assert st["body_status"] == "indexed"
    assert _body(db, pid) == body_before
    assert pid in db.search("New")            # old FTS metadata preserved
    assert pid not in db.search("Failed")     # rolled back
    # retry converges
    db.reindex_metadata(pid)
    st = _pis(db, pid)
    assert st["metadata_status"] == "indexed" and st["metadata_error"] == ""
    assert pid in db.search("Failed")
    assert pid in db.search("uniqueBodyMarker")


# ------------------------------------------------- body transitions

def test_body_missing_to_indexed_and_failures_preserve_old_body(env):
    cfg, db, store = env
    pid = _paper(db, "body")
    assert _pis(db, pid)["body_status"] == "missing"
    res = store.md_reconvert(
        paper_id=pid, idempotency_key="md-b1",
        md_text="# Body\n\noldBodyMarker one")
    db.reindex_fts(pid)
    assert _pis(db, pid)["body_status"] == "indexed"
    assert db.search("oldBodyMarker") == [pid]
    asset_id = res["asset_id"]
    asset_path = Path(res["origin_path"])
    old_body = _body(db, pid)

    # replace content: new asset/link, old asset/link/file kept, body rebuilt
    res2 = store.md_reconvert(
        paper_id=pid, idempotency_key="md-b2",
        md_text="# Body\n\nnewBodyMarker two")
    db.reindex_fts(pid)
    assert res2["asset_id"] != asset_id
    assert asset_path.is_file()
    assert _ais(db, asset_id)["state"] == "indexed"
    assert _ais(db, res2["asset_id"])["state"] == "indexed"
    assert db.search("newBodyMarker") == [pid]
    assert db.search("oldBodyMarker") == []
    assert _pis(db, pid)["body_status"] == "indexed"
    new_body = _body(db, pid)

    # missing indexed asset: asset state -> missing via validation, paper fanout
    # rebuild fails and preserves the previous FTS body
    path2 = Path(res2["origin_path"])
    saved = path2.read_bytes()
    path2.unlink()
    v = db.validate_asset(res2["asset_id"])
    assert v["changed"] is True
    assert v["state"] == "missing"
    assert db._conn.execute(
        "SELECT status FROM assets WHERE asset_id=?",
        (res2["asset_id"],)).fetchone()[0] == "missing"
    assert _ais(db, res2["asset_id"])["state"] == "missing"
    st = _pis(db, pid)
    assert st["body_status"] in ("stale", "error")
    assert _body(db, pid) == new_body          # old body preserved
    assert db.search("newBodyMarker") == [pid]

    # restoring the file + validation converges back to indexed
    path2.write_bytes(saved)
    v2 = db.validate_asset(res2["asset_id"])
    assert v2["state"] == "indexed"
    assert _pis(db, pid)["body_status"] == "indexed"
    assert db.search("newBodyMarker") == [pid]

    # tampered bytes while state says indexed: rebuild fails, preserves old
    # body, triggers asset validation which records error without touching file
    tampered = b"# Tampered\n\nshouldNotAppear"
    path2.write_bytes(tampered)
    r = db.rebuild_paper_body(pid)
    assert r["status"] == "error"
    assert r["triggers"] == [res2["asset_id"]]
    assert _body(db, pid) == new_body
    assert db.search("shouldNotAppear") == []
    assert db.search("newBodyMarker") == [pid]
    ais = _ais(db, res2["asset_id"])
    assert ais["state"] == "error"
    assert db._conn.execute(
        "SELECT status FROM assets WHERE asset_id=?",
        (res2["asset_id"],)).fetchone()[0] == "error"
    assert _pis(db, pid)["body_status"] == "error"
    assert path2.read_bytes() == tampered      # validation never rewrites files

    # restore correct bytes -> validation + fanout rebuild -> indexed
    path2.write_bytes(saved)
    assert db.validate_asset(res2["asset_id"])["state"] == "indexed"
    assert _pis(db, pid)["body_status"] == "indexed"
    assert db.search("newBodyMarker") == [pid]


def test_shared_asset_fanout_search_enabled_isolation_and_failure_isolation(env, monkeypatch):
    cfg, db, store = env
    a = _paper(db, "shared-a")
    b = _paper(db, "shared-b")
    md = store.md_reconvert(
        paper_id=a, idempotency_key="shared-md",
        md_text="# Shared\n\nsharedMarker content")
    # explicit reuse creates a second link to the same asset on b
    re = store.upload(
        paper_id=b, kind="md", filename="shared.md",
        reuse_asset_id=md["asset_id"], replace=False,
        search_enabled=True, idempotency_key="shared-b-link")
    assert re["asset_id"] == md["asset_id"] and re["reused"] is True
    assert set(db.search("sharedMarker")) == {a, b}
    assert _pis(db, a)["body_status"] == "indexed"
    assert _pis(db, b)["body_status"] == "indexed"

    # turning search off on A affects only A; B keeps its body
    store.set_search_enabled(paper_id=a, enabled=False,
                             idempotency_key="a-off")
    assert _pis(db, a)["body_status"] == "missing"
    assert _pis(db, b)["body_status"] == "indexed"
    assert db.search("sharedMarker") == [b]

    # asset state change fans out only to papers with active search-enabled md
    path = Path(md["origin_path"])
    saved = path.read_bytes()
    path.unlink()
    db.validate_asset(md["asset_id"])
    st_a = _pis(db, a)
    st_b = _pis(db, b)
    assert st_b["body_status"] in ("stale", "error")
    assert st_a["body_status"] == "missing"    # A was not selected by fanout
    body_b = db._conn.execute(
        "SELECT md_body FROM papers_fts WHERE papers_id=?", (b,)).fetchone()[0]
    assert "sharedMarker" in body_b            # B old body preserved
    assert db.search("sharedMarker") == [b]

    # per-paper failure isolation: one paper raising does not stop the other
    path.write_bytes(saved)
    # validation restores status/indexed and fans out to B (A stays search-off)
    assert db.validate_asset(md["asset_id"])["state"] == "indexed"
    assert _pis(db, b)["body_status"] == "indexed"
    store.set_search_enabled(paper_id=a, enabled=True,
                             idempotency_key="a-on")
    assert set(db.search("sharedMarker")) == {a, b}

    real_rebuild = db.rebuild_paper_body
    calls = {"n": 0}

    def flaky(paper_id, *, cfg=None, root=None):
        calls["n"] += 1
        if paper_id == a:
            raise RuntimeError("injected per-paper failure")
        return real_rebuild(paper_id, cfg=cfg, root=root)
    monkeypatch.setattr(db, "rebuild_paper_body", flaky)
    out = db.rebuild_papers_for_asset(md["asset_id"])
    assert out["ok"] is False
    assert [e["paper_id"] for e in out["errors"]] == [a]
    assert any(p["paper_id"] == b for p in out["papers"])
    assert _pis(db, a)["body_status"] == "error"
    # B rebuilt successfully (status indexed or error only if asset missing; here indexed)
    assert _pis(db, b)["body_status"] == "indexed"
    monkeypatch.setattr(db, "rebuild_paper_body", real_rebuild)


def test_no_enabled_md_clears_body_when_rebuild_succeeds(env):
    cfg, db, store = env
    pid = _paper(db, "clear")
    m1 = store.md_reconvert(
        paper_id=pid, idempotency_key="md-p1",
        md_text="# One\n\nalphaMarker")
    # second active search-enabled supplement md link (replace=False)
    m2 = store.upload(
        paper_id=pid, kind="md", filename="second.md",
        data=b"# Two\n\nbetaMarker", replace=False,
        search_enabled=True, idempotency_key="md-sup")
    assert m2["role"] == "supplement"
    assert db.search("alphaMarker") == [pid]
    assert db.search("betaMarker") == [pid]
    s = _pis(db, pid)
    assert s["body_status"] == "indexed"

    # one source unavailable -> partial rebuild from the indexed one
    p2 = Path(m2["origin_path"])
    saved2 = p2.read_bytes()
    p2.unlink()
    db.validate_asset(m2["asset_id"])
    s = _pis(db, pid)
    assert s["body_status"] == "partial"
    assert "alphaMarker" in _body(db, pid)
    assert db.search("betaMarker") == []
    assert db.search("alphaMarker") == [pid]

    # all sources unavailable -> failure keeps previous FTS body
    p1 = Path(m1["origin_path"])
    saved1 = p1.read_bytes()
    p1.unlink()
    db.validate_asset(m1["asset_id"])
    s = _pis(db, pid)
    assert s["body_status"] in ("stale", "error")
    body_kept = _body(db, pid)
    assert body_kept and "alphaMarker" in body_kept

    # disabling search on every md link clears the body on successful rebuild
    store.set_search_enabled(paper_id=pid, enabled=False,
                             idempotency_key="off-all")
    s = _pis(db, pid)
    assert s["body_status"] == "missing"
    assert _body(db, pid) == ""
    assert db.search("alphaMarker") == []
    # restore files and re-enable search -> indexed again
    p1.write_bytes(saved1)
    p2.write_bytes(saved2)
    for aid in (m1["asset_id"], m2["asset_id"]):
        db.validate_asset(aid)
    store.set_search_enabled(paper_id=pid, enabled=True,
                             idempotency_key="on-all")
    s = _pis(db, pid)
    assert s["body_status"] == "indexed"
    assert db.search("alphaMarker") == [pid]
    assert db.search("betaMarker") == [pid]
