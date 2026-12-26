"""跨操作回归，仅在 client 的临时库和合成附件上运行。"""
import hashlib
import sqlite3
from pathlib import Path

import pytest

from lithub import managed_v2 as mv


def pair(db):
    ids = [db.upsert_paper(name)[0] for name in ("left", "right")]
    for pid in ids:
        db.set_field(pid, "title", "Same title", "manual", 1.0)
    return ids


def attach(db, pid, path, kind="pdf"):
    db.upsert_file(pid, kind, path, path.name, hashlib.sha256(path.read_bytes()).hexdigest(),
                   path.stat().st_size, "")


@pytest.mark.parametrize("kind", ["pdf", "md"])
def test_rename_and_purge_same_title(client, tmp_path, kind):
    import lithub.main as m
    a, b = pair(m.db)
    paths = []
    for pid in (a, b):
        src = tmp_path / f"{pid}.{kind}"
        src.write_text(str(pid))
        dst = (mv.land_pdf(m.cfg, m.db, pid, src) if kind == "pdf" else
               mv.land_mineru_artifacts(m.cfg, m.db, pid, src, [])["md_path"])
        attach(m.db, pid, dst, kind)
        paths.append(dst)
    assert m._resolve_file(b, kind)[0] == paths[1]
    client.patch(f"/api/papers/{b}", json={"title": "Renamed"})
    r = client.post("/api/papers/delete-batch", json={"paper_ids": [b], "delete_managed": True})
    assert r.json()["results"][0]["purged"]["files_removed"] == 1
    assert paths[0].read_text() == str(a) and not paths[1].exists()


def test_shared_and_replaced_files_are_not_purged(client, tmp_path):
    """A shared asset stays while any paper link references it; replacing
    content creates a new asset and keeps the old file/link, and explicit
    managed purge only touches unreferenced managed copies."""
    import lithub.main as m
    from lithub.asset_store import AssetStore
    a, b = pair(m.db)
    store = AssetStore(m.cfg, m.db)
    payload = b"%PDF-1.4 shared asset bytes " + b"s" * 64
    r1 = store.upload_pdf(paper_id=a, filename="shared.pdf", data=payload,
                          idempotency_key="shared-a")
    # explicit reuse creates a second link to the SAME asset, no new file
    r2 = store.upload_pdf(paper_id=b, filename="shared.pdf", data=payload,
                          reuse_asset_id=r1["asset_id"],
                          idempotency_key="shared-b")
    assert r2["asset_id"] == r1["asset_id"] and r2["reused"] is True
    shared_path = Path(r1["origin_path"])
    assert shared_path.is_file()
    assert len(list((m.cfg.root / "data" / "library").glob("*.pdf"))) == 1

    # deleting a with managed purge must NOT delete a file still linked by b
    rr = client.delete(f"/api/papers/{a}?delete_managed=true")
    assert rr.status_code == 200
    assert shared_path.is_file()
    assert m._resolve_file(b, "pdf")[0] == shared_path

    # replacing b's content creates a new asset/file; old shared file stays
    new_payload = b"%PDF-1.4 replaced version " + b"r" * 72
    r3 = store.upload_pdf(paper_id=b, filename="replaced.pdf", data=new_payload,
                          idempotency_key="replace-b")
    assert r3["asset_id"] != r1["asset_id"]
    new_path = Path(r3["origin_path"])
    assert new_path.is_file() and new_path != shared_path
    assert shared_path.is_file() and shared_path.read_bytes() == payload
    old_link = m.db._conn.execute(
        "SELECT role,status FROM paper_assets WHERE paper_id=? AND asset_id=?",
        (b, r1["asset_id"])).fetchone()
    assert old_link["role"] == "previous" and old_link["status"] == "superseded"
    assert m._resolve_file(b, "pdf")[0] == new_path

    # delete b without attachments keeps the new managed copy
    client.delete(f"/api/papers/{b}")
    assert new_path.is_file() and shared_path.is_file()
    # a fresh uploaded paper deleted WITH attachments purges only its copy
    r4 = store.upload_pdf(paper_id=None, folder="purge-me", filename="p.pdf",
                          data=b"%PDF-1.4 purge " + b"p" * 64,
                          idempotency_key="purge-me")
    assert Path(r4["origin_path"]).is_file()
    client.delete(f"/api/papers/{r4['paper_id']}?delete_managed=true")
    assert not Path(r4["origin_path"]).exists()
    assert new_path.is_file() and shared_path.is_file()  # unlinked old assets remain


def test_edit_merge_and_undo_preserve_bodies_and_relations(client, tmp_path):
    import lithub.main as m
    db = m.db
    a, b = pair(db)
    db.set_field(b, "kind", "thesis", "manual", 1)
    db.set_field(b, "notes", "old note", "manual", 1)
    db.set_field(b, "authors", ["Second"], "manual", 1)
    db.set_field(a, "authors", ["First"], "filename", .55)
    group = db.create_group("Archive")
    db.group_add_papers(group, [b])
    db.set_paper_skip(b, "no_access", "reason")
    job = db.create_job("import", b, "done", "")
    for pid, body in [(a, "firstbody 中文子串"), (b, "secondbody 文献索引")]:
        path = tmp_path / f"{pid}.md"
        path.write_text(body, encoding="utf8")
        attach(db, pid, path, "md")
        db.set_status(pid, md_status="available")
        db.reindex_fts(pid, body)
    before = db.paper_row(b)
    original = dict(db.get_file(b, "md"))
    client.patch(f"/api/papers/{a}", json={"year": 2020})
    assert db.search("firstbody") == [a] and db.search_substring("中文子串") == [a]
    mid = db.merge_papers(a, b)["merge_log_id"]
    assert db.search("secondbody") == [a] and db._paper_detail(a)["authors"] == ["First"]
    client.patch(f"/api/papers/{a}", json={"notes": "new note"})
    assert db.undo_merge(mid)["restored_paper_id"] == b
    assert db.paper_row(a)["notes"] == "new note" and db.paper_row(b) == before
    assert dict(db.get_file(b, "md")) == original
    assert db.group_paper_ids(group) == [b] and db.paper_skip(b)["reason"] == "reason"
    # audit rows are append-only: deleting the dropped paper cleaned the old
    # job reference (FK ON DELETE SET NULL), undo must not rewrite it and
    # instead appends a new merge_undo job for the restored paper.
    assert db._conn.execute(
        "SELECT paper_id FROM jobs WHERE id=?", (job,)).fetchone()[0] is None
    undo_jobs = db._conn.execute(
        "SELECT paper_id, detail FROM jobs WHERE kind='merge_undo' "
        "ORDER BY id").fetchall()
    assert undo_jobs and undo_jobs[-1]["paper_id"] == b
    assert f"merge_log#{mid}" in undo_jobs[-1]["detail"]
    assert db.search("firstbody") == [a] and db.search("secondbody") == [b]
    assert db.search_substring("文献索引") == [b]
    db.reindex_fts(a, "")
    assert not db.search("firstbody")


def test_conflicting_reimport_is_retryable(client):
    import lithub.main as m
    db = m.db
    a, b = pair(db)
    db.add_tag(b, "from-drop")
    mid = db.merge_papers(a, b)["merge_log_id"]
    other = db.upsert_paper("right")[0]
    assert client.post(f"/api/merge/undo/{mid}").status_code == 409
    assert not db.list_merges()[0]["undone"]
    assert db._paper_detail(a)["tags"] == ["from-drop"]
    client.delete(f"/api/papers/{other}")
    assert client.post(f"/api/merge/undo/{mid}").status_code == 200


@pytest.mark.parametrize("undo", [False, True])
def test_late_failure_rolls_back_everything(client, monkeypatch, undo, tmp_path):
    import lithub.main as m
    db = m.db
    a, b = pair(db)
    md = tmp_path / "b.md"
    md.write_text("rollbackbody", encoding="utf-8")
    attach(db, b, md, "md")
    assert db.search("rollbackbody") == [b]
    jobs_before = db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    if undo:
        mid = db.merge_papers(a, b)["merge_log_id"]
        jobs_before = db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("injected failure")
    # late audit write shares the merge/undo transaction; patching it proves
    # the whole transaction rolls back (no partial merge/undo state).
    monkeypatch.setattr(db, "_create_job_in_tx", fail)
    with pytest.raises(sqlite3.OperationalError):
        db.undo_merge(mid) if undo else db.merge_papers(a, b)
    assert (db.paper_row(b) is None) == undo
    assert len(db.list_merges()) == int(undo)
    if undo:
        assert db.list_merges()[0]["undone"] in (0, False)
        assert db._conn.execute(
            "SELECT undone FROM merge_log WHERE id=?", (mid,)).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT COUNT(*) FROM jobs").fetchone()[0] == jobs_before
    assert db.search("rollbackbody") == [a if undo else b]
    assert not db._conn.in_transaction


def test_v2_purge_updates_asset_index_and_paper_status(client):
    """Standalone managed purge records missing asset/index state and
    rebuilds paper index status instead of leaving stale 'indexed' rows."""
    import lithub.main as m
    from lithub import maintenance
    from lithub import managed_v2 as mv2
    from lithub.asset_store import AssetStore

    pid, _ = m.db.upsert_paper("purge-standalone", import_root="test")
    store = AssetStore(m.cfg, m.db)
    pdf = store.upload_pdf(paper_id=pid, filename="p.pdf",
                           data=b"%PDF-1.4 purge pdf " + b"p" * 32,
                           idempotency_key="purge-pdf")
    md = store.md_reconvert(
        paper_id=pid, idempotency_key="purge-md",
        md_text="# Purge\n\n![](images/fig.png)\n\npurgeBodyMarker",
        images={"images/fig.png": b"FIGDATA"})
    ids = [pdf["asset_id"], md["asset_id"], md["image_assets"][0]["asset_id"]]
    res = mv2.purge_managed(m.cfg, m.db, pid)
    assert res["files_removed"] == 3
    for aid in ids:
        status = m.db._conn.execute(
            "SELECT status FROM assets WHERE asset_id=?", (aid,)).fetchone()[0]
        st = dict(m.db._conn.execute(
            "SELECT state, indexed_sha256, error FROM asset_index_state "
            "WHERE asset_id=?", (aid,)).fetchone())
        assert status == "missing"
        assert st["state"] == "missing"
        assert st["indexed_sha256"] is None
    pis = dict(m.db._conn.execute(
        "SELECT metadata_status, body_status FROM paper_index_status "
        "WHERE paper_id=?", (pid,)).fetchone())
    assert pis["body_status"] in ("stale", "error")
    # old FTS body preserved on failed rebuild
    body = m.db.indexed_body(pid)
    assert "purgeBodyMarker" in body
    ver = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    codes = {e["code"] for e in ver["errors"]}
    assert "ASSET_MISSING" not in codes
    assert "ASSET_INDEX_STATE_MISMATCH" not in codes
    assert ver["ok"] is True, ver["errors"]
    assert ver["recorded_missing_assets"] >= 3


def test_delete_with_managed_purge_and_shared_md_images_protected(client):
    import lithub.main as m
    from lithub import maintenance
    from lithub import managed_v2 as mv2
    from lithub.asset_store import AssetStore

    store = AssetStore(m.cfg, m.db)
    # ---- delete paper via API with delete_managed=true -------------------
    pid, _ = m.db.upsert_paper("delete-purge", import_root="test")
    pdf = store.upload_pdf(paper_id=pid, filename="d.pdf",
                           data=b"%PDF-1.4 delete purge " + b"d" * 32,
                           idempotency_key="delete-pdf")
    md = store.md_reconvert(
        paper_id=pid, idempotency_key="delete-md",
        md_text="# Delete\n\n![](images/del.png)\n\ndeleteBodyMarker",
        images={"images/del.png": b"DELIMG"})
    ids = [pdf["asset_id"], md["asset_id"], md["image_assets"][0]["asset_id"]]
    r = client.delete(f"/api/papers/{pid}?delete_managed=true")
    assert r.status_code == 200, r.text
    assert r.json()["purged"]["files_removed"] == 3
    assert m.db.paper_row(pid) is None
    for aid in ids:
        status = m.db._conn.execute(
            "SELECT status FROM assets WHERE asset_id=?", (aid,)).fetchone()[0]
        st = dict(m.db._conn.execute(
            "SELECT state, indexed_sha256 FROM asset_index_state "
            "WHERE asset_id=?", (aid,)).fetchone())
        assert status == "missing"
        assert st["state"] == "missing" and st["indexed_sha256"] is None
    ver = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    codes = {e["code"] for e in ver["errors"]}
    assert "ASSET_MISSING" not in codes
    assert "ASSET_INDEX_STATE_MISMATCH" not in codes
    assert ver["ok"] is True, ver["errors"]

    # ---- shared MD asset: child image must never be purged while parent lives
    a, _ = m.db.upsert_paper("shared-purge-a", import_root="test")
    b, _ = m.db.upsert_paper("shared-purge-b", import_root="test")
    smd = store.md_reconvert(
        paper_id=a, idempotency_key="share-md",
        md_text="# Shared\n\n![](images/shared.png)\n\nsharedPurgeBody",
        images={"images/shared.png": b"SHAREDIMG"})
    store.upload(paper_id=b, kind="md", filename="shared.md",
                 reuse_asset_id=smd["asset_id"], replace=False,
                 search_enabled=True, idempotency_key="share-b")
    img_id = smd["image_assets"][0]["asset_id"]
    img_path = Path(smd["image_assets"][0]["path"])
    md_path = Path(smd["origin_path"])
    assert img_path.is_file()
    res = mv2.purge_managed(m.cfg, m.db, a)
    assert res["files_removed"] == 0
    assert md_path.is_file() and img_path.is_file()
    assert m.db._conn.execute(
        "SELECT 1 FROM paper_assets WHERE paper_id=? AND asset_id=? "
        "AND status<>'superseded'", (b, smd["asset_id"])).fetchone() is not None
    comp = m.db._conn.execute(
        "SELECT child_asset_id, relative_path FROM asset_components "
        "WHERE parent_asset_id=?", (smd["asset_id"],)).fetchone()
    assert comp is not None and comp["child_asset_id"] == img_id
    assert comp["relative_path"] == "images/shared.png"
    for aid in (smd["asset_id"], img_id):
        row = m.db._conn.execute(
            "SELECT status, sha256 FROM assets WHERE asset_id=?", (aid,)).fetchone()
        st = dict(m.db._conn.execute(
            "SELECT state, indexed_sha256 FROM asset_index_state "
            "WHERE asset_id=?", (aid,)).fetchone())
        assert row["status"] == "available"
        assert st["state"] == "indexed"
        assert st["indexed_sha256"] == row["sha256"]
    assert set(m.db.search("sharedPurgeBody")) == {a, b}


def test_rollback_duplicate_marks_refreshes_md_body_source_key(client):
    import lithub.main as m
    from lithub import maintenance
    from lithub.asset_store import AssetStore

    pid, _ = m.db.upsert_paper("dup-body", import_root="test")
    store = AssetStore(m.cfg, m.db)
    md = store.md_reconvert(paper_id=pid, idempotency_key="dup-md-body",
                            md_text="# Dup\n\nduplicateBodyMarker")
    m.db.reindex_fts(pid)
    r = client.post(f"/api/files/{md['link_id']}/status",
                    json={"status": "duplicate"})
    assert r.status_code == 200, r.text
    row = m.db._conn.execute(
        "SELECT status FROM paper_assets WHERE link_id=?",
        (md["link_id"],)).fetchone()
    assert row[0] == "duplicate"
    key_dup = m.db._conn.execute(
        "SELECT body_source_key FROM paper_index_status WHERE paper_id=?",
        (pid,)).fetchone()[0]
    r2 = client.post("/api/duplicates/files/rollback")
    assert r2.status_code == 200 and r2.json()["files_restored"] >= 1
    assert m.db._conn.execute(
        "SELECT status FROM paper_assets WHERE link_id=?",
        (md["link_id"],)).fetchone()[0] == "indexed"
    key_idx = m.db._conn.execute(
        "SELECT body_source_key FROM paper_index_status WHERE paper_id=?",
        (pid,)).fetchone()[0]
    assert key_idx != key_dup
    vb = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    assert vb["ok"] is True, vb["errors"]
    assert "INDEX_BODY_SOURCE_KEY_DRIFT" not in {e["code"] for e in vb["errors"]}

    # auto-mark + rollback path with two identical MD contents
    p1, _ = m.db.upsert_paper("dup-auto-1", import_root="test")
    p2, _ = m.db.upsert_paper("dup-auto-2", import_root="test")
    for p in (p1, p2):
        store.md_reconvert(paper_id=p, idempotency_key=f"dup-auto-{p}",
                           md_text="# Auto\n\nautoDuplicateMarker")
        m.db.reindex_fts(p)
    r3 = client.post("/api/duplicates/files/auto-mark")
    assert r3.status_code == 200 and r3.json()["files_marked"] >= 1
    r4 = client.post("/api/duplicates/files/rollback")
    assert r4.status_code == 200 and r4.json()["files_restored"] >= 1
    vb2 = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    assert vb2["ok"] is True, vb2["errors"]


def test_enrich_smart_reindexes_metadata_after_writes(client, monkeypatch):
    import json as _json
    import lithub.main as m
    import lithub.connectors.ai as ai_mod
    from lithub import maintenance
    from lithub.asset_store import AssetStore

    pid, _ = m.db.upsert_paper("smart-enrich", import_root="test")
    m.db.set_field(pid, "title", "Old", "manual", 1.0)
    store = AssetStore(m.cfg, m.db)
    store.md_reconvert(paper_id=pid, idempotency_key="smart-enrich-md",
                       md_text="# Old\n\nsome markdown for smart enrich")
    m.db.reindex_fts(pid)

    class FakeAI:
        def __init__(self, *a, **k):
            pass

        def chat(self, sys_prompt, user, max_tokens=2048):
            return _json.dumps({"journal": "Smart Journal",
                                "authors": ["Smart Author"]})

    monkeypatch.setattr(ai_mod, "AiProvider", FakeAI)
    r = client.post(f"/api/enrich/smart/{pid}")
    assert r.status_code == 200, r.text
    row = m.db.paper_row(pid)
    assert row["journal"] == "Smart Journal"
    authors = [x[0] for x in m.db._conn.execute(
        "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
        "WHERE pa.paper_id=? ORDER BY pa.position", (pid,))]
    assert authors == ["Smart Author"]
    fts = m.db._conn.execute(
        "SELECT title, journal, authors_text FROM papers_fts WHERE papers_id=?",
        (pid,)).fetchone()
    assert fts["journal"] == "Smart Journal"
    assert fts["authors_text"] == "Smart Author"
    assert m.db._conn.execute(
        "SELECT metadata_status FROM paper_index_status WHERE paper_id=?",
        (pid,)).fetchone()[0] == "indexed"
    assert pid in m.db.search("Smart Journal")
    vb = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    assert vb["ok"] is True, vb["errors"]


def test_import_root_smart_title_fixup_refreshes_metadata_fts(
        client, tmp_path, monkeypatch):
    import lithub.main as m
    import lithub.classify as clf
    from lithub import maintenance

    root = tmp_path / "bibroot"
    folder = root / "De Silva 2022 J. Phys. Conf. Ser. 2265 042068"
    folder.mkdir(parents=True)
    (folder / "paper.pdf").write_bytes(b"%PDF-1.4 bibtex root paper " + b"b" * 40)
    monkeypatch.setattr(clf, "fuzzy_complete_title",
                        lambda *a, **k: (None, {}))
    r = client.post("/api/import", json={"root": str(root), "enrich": False})
    assert r.status_code == 200, r.text
    rows = client.get("/api/papers").json()
    p = next(x for x in rows if "De Silva" in x["folder"])
    assert p["title"] is None
    assert p["journal"] == "J. Phys. Conf. Ser."
    fts = m.db._conn.execute(
        "SELECT title, journal, authors_text FROM papers_fts WHERE papers_id=?",
        (p["id"],)).fetchone()
    assert fts["title"] == ""
    assert fts["journal"] == "J. Phys. Conf. Ser."
    assert fts["authors_text"] == "De Silva"
    assert m.db._conn.execute(
        "SELECT metadata_status FROM paper_index_status WHERE paper_id=?",
        (p["id"],)).fetchone()[0] == "indexed"
    vb = maintenance.verify_library(m.cfg.db_path(), root=m.cfg.root, cfg=m.cfg)
    assert vb["ok"] is True, vb["errors"]
