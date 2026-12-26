"""2.0-a.2 merge/undo snapshot, transaction and conflict tests (tmp only)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from lithub import indexing, merge_snapshot
from lithub.asset_store import AssetStore
from lithub.config import Config
from conftest import open_test_db


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def env(tmp_path, db):
    cfg = Config.load(tmp_path)
    return cfg, db, AssetStore(cfg, db)


def _paper(db, folder):
    pid, _ = db.upsert_paper(folder, import_root="test")
    return pid


def _attach_md(tmp_path, db, pid, name, body):
    p = tmp_path / f"{name}.md"
    p.write_text(body, encoding="utf-8")
    db.upsert_file(pid, "md", p, f"{name}.md", _sha(p.read_bytes()),
                   p.stat().st_size, "")
    return p


def _attach_pdf(tmp_path, db, pid, name, data):
    p = tmp_path / f"{name}.pdf"
    p.write_bytes(data)
    db.upsert_file(pid, "pdf", p, f"{name}.pdf", _sha(data), len(data), "")
    return p


def _snapshot_row(db, mid):
    return dict(db._conn.execute("SELECT * FROM merge_log WHERE id=?",
                                 (mid,)).fetchone())


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _to_legacy_v2a1(snap):
    """Reverse-map a current snapshot to the 2.0-a.1 legacy-dict-v2a1 shape."""
    drop = snap["drop"]
    keep = snap["keep"]
    files = []
    for l in drop["links"]:
        d = {
            "link_id": l["link_id"], "legacy_file_id": l["legacy_file_id"],
            "paper_id": l["paper_id"], "asset_id": l["asset_id"],
            "role": l["role"], "search_enabled": l["search_enabled"],
            "status": l["status"], "rel_path": l["rel_path"],
            "created_at": l["created_at"], "asset_kind": l["asset_kind"],
            "sha256": l["asset_sha256"], "size": l["asset_size"],
            "storage_rel": l["asset_storage_rel"],
            "origin_path": l["asset_origin_path"],
            "asset_status": l["asset_status"], "moved": l["moved"],
            "original_role": l["role"],
            "original_rel_path": l["rel_path"],
        }
        if l["moved"]:
            d["moved_role"] = l["moved_role"]
            d["moved_rel_path"] = l["moved_rel_path"]
        files.append(d)
    skip = None
    if drop["skip"]:
        skip = dict(drop["skip"])
        skip["paper_id"] = drop["row"]["id"]
    fill_records = []
    for r in keep["fill_records"]:
        rec = {
            "field": r["field"], "old_value": r["old_value"],
            "old_provenance": r["old_provenance"],
            "written_value": r["written_value"],
            "written_provenance_value": r["written_provenance_value"],
        }
        if r["field"] == "authors":
            rec["old_authors"] = r["old_value"]
        else:
            rec["old_doi_normalized"] = r["old_doi_normalized"]
        fill_records.append(rec)
    return {
        "snapshot_format": "legacy-dict-v2a1",
        "drop": {
            "row": drop["row"], "provenance": drop["provenance"],
            "authors": drop["authors"],
            "tags": [t["name"] for t in drop["tags"]],
            "files": files, "groups": drop["groups"], "skip": skip,
            "job_ids": [], "ai_outputs": drop["ai_outputs"],
            "body": drop["body"],
        },
        "keep": {
            "row_before": keep["row_before"],
            "authors_before": keep["authors_before"],
            "notes_before": keep["notes_before"],
            "tags_before": [t["name"] for t in keep["tags_before"]],
            "filled_fields": [r["field"] for r in keep["fill_records"]],
            "fill_records": fill_records,
            "moved_file_ids": [l["link_id"] for l in drop["links"]
                               if l["moved"]],
            "body_before": keep["body_before"],
            "added_tags": [t["name"] for t in keep["added_tags"]],
            "notes_after": keep["notes_after"],
        },
    }


# ------------------------------------------------------- snapshot + undo

def test_merge_snapshot_is_canonical_hashed_and_restores_everything(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep")
    b = _paper(db, "drop")
    db.set_field(a, "title", "Keep title", "manual", 1.0)
    db.set_field(b, "title", "Drop title", "filename", 0.55)
    db.set_field(b, "kind", "thesis", "manual", 1.0)
    db.set_field(b, "year", 2021, "manual", 1.0)
    db.set_field(b, "journal", "Journal D", "crossref", 0.9)
    db.set_field(b, "doi", "10.1000/drop", "manual", 1.0)
    db.set_field(b, "abstract", "Drop abstract", "manual", 1.0)
    db.set_field(b, "authors", ["Second Author", "Another"], "manual", 1.0)
    db.set_field(b, "notes", "drop note", "manual", 1.0)
    db.add_tag(a, "keep-tag")
    db.add_tag(b, "from-drop")
    gid = db.create_group("Archive")
    db.group_add_papers(gid, [b])
    db.set_paper_skip(b, "no_access", "reason", "human")
    db.save_ai_output(b, "summarize", "AI content", "model-x")
    ai_id = db._conn.execute(
        "SELECT id FROM ai_outputs WHERE paper_id=?", (b,)).fetchone()[0]
    old_job = db.create_job("import", b, "done", "old")
    md_b = _attach_md(tmp_path, db, b, "drop_md", "dropBodyMarker")
    pdf_b = _attach_pdf(tmp_path, db, b, "drop_pdf", b"%PDF-1.4 drop")
    db.set_status(b, pdf_status="available", md_status="available")
    db.reindex_fts(b)
    drop_before = db.paper_row(b)
    drop_prov_before = db.provenance(b)
    drop_authors_before = [r[0] for r in db._conn.execute(
        "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
        "WHERE pa.paper_id=? ORDER BY pa.position", (b,))]
    drop_labels_before = db._tag_records(db._conn, b)
    drop_groups_before = [gid]
    drop_skip_before = db.paper_skip(b)
    drop_ai_before = [dict(r) for r in db._conn.execute(
        "SELECT * FROM ai_outputs WHERE paper_id=?", (b,))]
    drop_links_before = [dict(r) for r in db._conn.execute(
        "SELECT pa.*, a.sha256, a.kind FROM paper_assets pa JOIN assets a "
        "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? ORDER BY pa.link_id", (b,))]
    assets_before = db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    legacy_before = db._conn.execute(
        "SELECT COUNT(*) FROM files_legacy").fetchone()[0]
    files_before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in (md_b, pdf_b)}

    res = db.merge_papers(a, b)
    assert res["kept"] == "keep" and res["dropped"] == "drop"
    mid = res["merge_log_id"]
    row = _snapshot_row(db, mid)
    assert row["snapshot_version"] == 1
    assert row["merge_algo_version"] == 1
    assert row["schema_version"] == 2
    snap = json.loads(row["snapshot"])
    assert row["snapshot"] == _canonical(snap)
    assert row["snapshot_sha256"] == hashlib.sha256(
        row["snapshot"].encode("utf-8")).hexdigest()
    assert snap["format"] == "lithub.merge_snapshot" and snap["version"] == 1
    assert snap["merge_log_id"] == mid and snap["keep_id"] == a
    assert snap["drop_id"] == b
    assert set(snap["drop"]) == {"row", "provenance", "authors", "tags",
                                 "links", "groups", "skip", "ai_outputs", "body"}
    assert set(snap["keep"]) == {
        "row_before", "authors_before", "tags_before", "added_tags",
        "notes_before", "notes_after", "notes_applied", "fill_records",
        "moved_links", "body_before"}
    assert snap["drop"]["body"] == "dropBodyMarker"
    assert snap["keep"]["body_before"] == ""
    assert set(snap["keep"]["fill_records"][0]) == {
        "field", "old_value", "old_doi_normalized", "old_provenance",
        "written_value", "written_provenance_value",
        "written_provenance_source", "written_provenance_confidence"}

    # merged business state
    keep = db.paper_row(a)
    assert keep["journal"] == "Journal D" and keep["year"] == 2021
    assert keep["doi_normalized"] == "10.1000/drop"
    assert keep["title"] == "Keep title"            # existing value kept
    assert db._authors_list(db._conn, a) == ["Second Author", "Another"]
    assert db._tag_records(db._conn, a) == [
        {"name": "from-drop", "source": "merge",
         "source_ref": f"merge_log:{mid}"},
        {"name": "keep-tag", "source": "manual", "source_ref": None}]
    assert keep["notes"].endswith("[merged from drop] drop note")
    assert db.paper_row(b) is None
    assert db.search("dropBodyMarker") == [a]
    assert db.search("drop note") == [a]
    # dropped ai_outputs hidden while merged; jobs reference cleaned + audit appended
    assert db._conn.execute(
        "SELECT COUNT(*) FROM ai_outputs WHERE paper_id=?", (b,)).fetchone()[0] == 0
    assert db._conn.execute(
        "SELECT paper_id FROM jobs WHERE id=?", (old_job,)).fetchone()[0] is None
    jobs = [dict(r) for r in db._conn.execute(
        "SELECT kind, paper_id, detail FROM jobs ORDER BY id")]
    assert jobs[-1]["kind"] == "merge" and jobs[-1]["paper_id"] == a
    assert f"merge_log#{mid}" in jobs[-1]["detail"]
    # assets/legacy rows/files untouched
    assert db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == assets_before
    assert db._conn.execute(
        "SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
    assert all(p.is_file() for p in files_before)

    # ---- undo restores every business record exactly ---------------------
    u = db.undo_merge(mid)
    assert u == {"restored_paper_id": b, "restored_folder": "drop",
                 "kept_paper_id": a, "merge_log_id": mid}
    assert _snapshot_row(db, mid)["undone"] == 1
    assert db.paper_row(b) == drop_before
    assert db.paper_row(b)["kind"] == "thesis"
    assert db.provenance(b) == drop_prov_before
    assert db._authors_list(db._conn, b) == drop_authors_before
    assert db._tag_records(db._conn, b) == drop_labels_before
    assert [int(r[0]) for r in db._conn.execute(
        "SELECT group_id FROM paper_groups WHERE paper_id=? ORDER BY group_id",
        (b,))] == drop_groups_before
    assert db.paper_skip(b) == drop_skip_before
    assert [dict(r) for r in db._conn.execute(
        "SELECT * FROM ai_outputs WHERE paper_id=? ORDER BY id", (b,))] == drop_ai_before
    assert db._conn.execute(
        "SELECT id FROM ai_outputs WHERE id=?", (ai_id,)).fetchone() is not None
    links_after = [dict(r) for r in db._conn.execute(
        "SELECT pa.*, a.sha256, a.kind FROM paper_assets pa JOIN assets a "
        "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? ORDER BY pa.link_id", (b,))]
    assert links_after == drop_links_before
    # keeper reverted fields/tags/notes; old provenance removed
    keep_after = db.paper_row(a)
    assert keep_after["journal"] is None and keep_after["year"] is None
    assert keep_after["doi"] is None and keep_after["doi_normalized"] is None
    assert db._authors_list(db._conn, a) == []
    assert {t["name"]: t for t in db._tag_records(db._conn, a)} == {
        "keep-tag": {"name": "keep-tag", "source": "manual",
                     "source_ref": None}}
    assert keep_after["notes"] == ""
    # audit: old job not rewritten; a new merge_undo job appended
    assert db._conn.execute(
        "SELECT paper_id FROM jobs WHERE id=?", (old_job,)).fetchone()[0] is None
    undo_jobs = [dict(r) for r in db._conn.execute(
        "SELECT kind, paper_id, detail FROM jobs WHERE kind='merge_undo'")]
    assert len(undo_jobs) == 1 and undo_jobs[0]["paper_id"] == b
    assert f"merge_log#{mid}" in undo_jobs[0]["detail"]
    # FTS rebuilt from restored active links (not trusting snapshot statuses)
    assert db.search("dropBodyMarker") == [b]
    assert db.search("keep-tag") == []
    # legacy rows/assets/files untouched; no disk modifications
    assert db._conn.execute(
        "SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
    assert db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == assets_before
    for p, (data, mt) in files_before.items():
        assert p.read_bytes() == data and p.stat().st_mtime_ns == mt
    assert not db._conn.in_transaction


# ------------------------------------------------------- validation/hash

def test_undo_rejects_tampered_or_unsupported_snapshots_without_writes(
        tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep")
    b = _paper(db, "drop")
    _attach_md(tmp_path, db, b, "b_md", "snapBodyMarker")
    db.reindex_fts(b)
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    raw = row["snapshot"]
    snap = json.loads(raw)
    before_pis = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_index_status ORDER BY paper_id")]
    before_fts = [dict(r) for r in db._conn.execute(
        "SELECT papers_id, title, md_body FROM papers_fts ORDER BY papers_id")]

    def try_undo_with(snapshot_text, *, sha=None, version=None, algo=None,
                      schema=None, label=""):
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=?, "
            "snapshot_version=COALESCE(?, snapshot_version), "
            "merge_algo_version=COALESCE(?, merge_algo_version), "
            "schema_version=COALESCE(?, schema_version) WHERE id=?",
            (snapshot_text, sha, version, algo, schema, mid))
        db._conn.commit()
        with pytest.raises(ValueError) as ei:
            db.undo_merge(mid)
        assert not isinstance(ei.value, KeyError)
        assert _snapshot_row(db, mid)["undone"] == 0
        assert db.paper_row(b) is None and db.paper_row(a) is not None
        assert [dict(r) for r in db._conn.execute(
            "SELECT * FROM paper_index_status ORDER BY paper_id")] == before_pis
        assert [dict(r) for r in db._conn.execute(
            "SELECT papers_id, title, md_body FROM papers_fts ORDER BY papers_id")] == before_fts
        assert not db._conn.in_transaction
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=?, "
            "snapshot_version=1, merge_algo_version=1, schema_version=2 "
            "WHERE id=?", (raw, row["snapshot_sha256"], mid))
        db._conn.commit()

    # hash mismatch
    try_undo_with(raw + " ", sha=row["snapshot_sha256"], label="hash")
    # non-canonical formatting with matching hash -> rejected as non-canonical
    pretty = json.dumps(snap, ensure_ascii=False, sort_keys=True, indent=2)
    try_undo_with(pretty, sha=hashlib.sha256(pretty.encode()).hexdigest(),
                  label="canonical")
    # unknown top-level field (even with recomputed hash)
    bad = json.loads(raw); bad["future_field"] = 1
    txt = _canonical(bad)
    try_undo_with(txt, sha=hashlib.sha256(txt.encode()).hexdigest(), label="unknown")
    # unknown nested field
    bad2 = json.loads(raw); bad2["drop"]["row"]["surprise"] = "x"
    txt2 = _canonical(bad2)
    try_undo_with(txt2, sha=hashlib.sha256(txt2.encode()).hexdigest(), label="nested")
    # unsupported version / algo / schema
    bad3 = json.loads(raw); bad3["version"] = 2
    txt3 = _canonical(bad3)
    try_undo_with(txt3, sha=hashlib.sha256(txt3.encode()).hexdigest(),
                  version=2, label="version")
    bad4 = json.loads(raw); bad4["merge_algo_version"] = 2
    txt4 = _canonical(bad4)
    try_undo_with(txt4, sha=hashlib.sha256(txt4.encode()).hexdigest(),
                  algo=2, label="algo")
    bad5 = json.loads(raw); bad5["schema_version"] = 3
    txt5 = _canonical(bad5)
    try_undo_with(txt5, sha=hashlib.sha256(txt5.encode()).hexdigest(),
                  schema=3, label="schema")
    # unknown format / corrupt json
    try_undo_with("{not json", sha=row["snapshot_sha256"], label="json")
    bad6 = json.loads(raw); bad6["format"] = "other.format"
    txt6 = _canonical(bad6)
    try_undo_with(txt6, sha=hashlib.sha256(txt6.encode()).hexdigest(), label="format")
    # missing version columns on a current-format snapshot -> rejected
    for col, val in (("snapshot_version", 1), ("merge_algo_version", 1),
                     ("schema_version", 2)):
        db._conn.execute(f"UPDATE merge_log SET {col}=NULL WHERE id=?", (mid,))
        db._conn.commit()
        with pytest.raises(ValueError):
            db.undo_merge(mid)
        assert _snapshot_row(db, mid)["undone"] == 0
        assert db.paper_row(b) is None
        db._conn.execute(f"UPDATE merge_log SET {col}=? WHERE id=?", (val, mid))
        db._conn.commit()
    # JSON floats in version fields must be rejected (int only), even with a
    # recomputed canonical hash; the row column must also be an int.
    for field, float_val in (("schema_version", 2.0), ("version", 1.0),
                             ("merge_algo_version", 1.0)):
        badf = json.loads(raw)
        badf[field] = float_val
        txtf = _canonical(badf)
        shaf = hashlib.sha256(txtf.encode()).hexdigest()
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
            (txtf, shaf, mid))
        db._conn.commit()
        with pytest.raises(ValueError):
            merge_snapshot.validate_snapshot(badf, merge_log_row=row)
        with pytest.raises(ValueError):
            merge_snapshot.load_merge_snapshot(
                txtf, {**row, "snapshot": txtf, "snapshot_sha256": shaf})
        with pytest.raises(ValueError):
            db.undo_merge(mid)
        assert _snapshot_row(db, mid)["undone"] == 0
        assert db.paper_row(b) is None
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
            (raw, row["snapshot_sha256"], mid))
        db._conn.commit()
    with pytest.raises(ValueError):
        merge_snapshot.load_merge_snapshot(
            raw, {**row, "schema_version": 2.0})
    # missing written_provenance_value must not skip checks
    a2 = _paper(db, "keep2")
    b2 = _paper(db, "drop2")
    db.set_field(b2, "title", "Drop2 title", "filename", 0.55)
    mid2 = db.merge_papers(a2, b2)["merge_log_id"]
    r2 = _snapshot_row(db, mid2)
    s2 = json.loads(r2["snapshot"])
    s2["keep"]["fill_records"][0]["written_provenance_value"] = None
    t2 = _canonical(s2)
    db._conn.execute("UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
                     (t2, hashlib.sha256(t2.encode()).hexdigest(), mid2))
    db._conn.commit()
    with pytest.raises(ValueError):
        db.undo_merge(mid2)
    assert _snapshot_row(db, mid2)["undone"] == 0
    assert db.paper_row(b2) is None


# ------------------------------------------------------- legacy migrators

def test_legacy_v2a1_migrator_restores_and_v1_snapshot_refused(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep")
    b = _paper(db, "drop")
    db.set_field(a, "title", "Keep", "manual", 1.0)
    db.set_field(b, "journal", "J-legacy", "manual", 1.0)
    db.add_tag(b, "legtag")
    _attach_md(tmp_path, db, b, "leg_md", "legacyBodyMarker")
    db.reindex_fts(b)
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    snap = json.loads(row["snapshot"])
    old = _to_legacy_v2a1(snap)
    old_text = json.dumps(old, ensure_ascii=False)
    db._conn.execute(
        "UPDATE merge_log SET snapshot=?, snapshot_version=NULL, "
        "merge_algo_version=NULL, schema_version=NULL, snapshot_sha256=NULL "
        "WHERE id=?", (old_text, mid))
    db._conn.commit()
    # migrator is pure and produces the canonical current format
    norm = merge_snapshot.migrate_legacy_v2a1(old, merge_log_row=row)
    assert norm["format"] == "lithub.merge_snapshot"
    assert norm["schema_version"] == 2 and norm["version"] == 1
    assert norm["keep"]["moved_links"]
    # undo via migrator succeeds and restores the dropped paper
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    assert db.paper_row(b)["journal"] == "J-legacy"
    assert db.search("legacyBodyMarker") == [b]
    assert _snapshot_row(db, mid)["undone"] == 1

    # unknown field in legacy snapshot -> rejected
    bad = json.loads(old_text); bad["extra"] = 1
    db._conn.execute("UPDATE merge_log SET snapshot=?, undone=0 WHERE id=?",
                     (json.dumps(bad), mid))
    db._conn.commit()
    with pytest.raises(ValueError):
        db.undo_merge(mid)

    # old v1 dict snapshot (no snapshot_format) is refused explicitly
    a2 = _paper(db, "k2"); b2 = _paper(db, "d2")
    mid2 = db.merge_papers(a2, b2)["merge_log_id"]
    v1_raw = json.dumps({
        "drop": {"row": {"id": b2, "folder": "d2"}, "provenance": [],
                 "authors": [], "tags": [], "files": []},
        "keep": {"notes_before": "", "tags_before": [],
                 "filled_fields": [], "moved_file_ids": []},
    }, ensure_ascii=False)
    db._conn.execute(
        "UPDATE merge_log SET snapshot=?, snapshot_version=NULL, "
        "merge_algo_version=NULL, schema_version=NULL, snapshot_sha256=NULL "
        "WHERE id=?", (v1_raw, mid2))
    db._conn.commit()
    with pytest.raises(ValueError) as ei:
        db.undo_merge(mid2)
    assert "legacy v1" in str(ei.value).lower()
    assert _snapshot_row(db, mid2)["undone"] == 0
    assert db.paper_row(b2) is None


# ------------------------------------------------------- field-level keep

def test_field_level_keep_changes_and_provenance_restore(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep")
    b = _paper(db, "drop")
    db.set_field(a, "title", "Keep Title", "filename", 0.55)
    db.set_field(b, "journal", "Drop Journal", "manual", 1.0)
    db.set_field(b, "volume", "7", "manual", 1.0)
    db.set_field(b, "doi", "10.1000/abc", "manual", 1.0)
    db.set_field(b, "abstract", "Drop Abstract", "manual", 1.0)
    db.set_field(b, "authors", ["A One", "B Two"], "manual", 1.0)
    db.set_field(b, "notes", "drop notes", "manual", 1.0)
    mid = db.merge_papers(a, b)["merge_log_id"]
    keep = db.paper_row(a)
    assert keep["journal"] == "Drop Journal"
    assert keep["doi_normalized"] == "10.1000/abc"
    assert db._authors_list(db._conn, a) == ["A One", "B Two"]
    # keep title untouched (existing) -> not filled
    assert keep["title"] == "Keep Title"

    # later edits: journal manual replaced (keep), volume + authors changed,
    # abstract remains merge value, doi untouched, notes edited.
    assert db.set_field(a, "journal", "Later Journal", "manual", 1.0)
    assert db.set_field(a, "volume", "99", "manual", 1.0)
    db._conn.execute("UPDATE papers SET abstract='Edited Abstract' WHERE id=?", (a,))
    db._conn.execute("UPDATE papers SET notes='edited notes' WHERE id=?", (a,))
    db._conn.commit()
    # duplicate a later manual author edit through set_field (refused? manual
    # clear/replace is allowed from manual)
    assert db.set_field(a, "authors", ["Later Author"], "manual", 1.0)
    db.reindex_fts(a)
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    after = db.paper_row(a)
    # fields still at merge value revert
    assert after["doi"] is None and after["doi_normalized"] is None
    assert db._prov_row(db._conn, a, "doi") is None
    # fields edited after merge are preserved
    assert after["journal"] == "Later Journal"
    assert after["volume"] == "99"
    assert after["abstract"] == "Edited Abstract"
    assert after["notes"] == "edited notes"
    assert db._authors_list(db._conn, a) == ["Later Author"]
    prov = {p["field"]: p for p in db.provenance(a)}
    assert prov["journal"]["source"] == "manual"
    assert prov["authors"]["source"] == "manual"
    # abstract was changed without provenance update -> merge provenance remains
    # (value differs) so it must have been preserved by the value check.
    assert prov["abstract"]["value"] == "Drop Abstract"
    # dropped paper has old provenance restored
    drop_prov = {p["field"]: p for p in db.provenance(b)}
    assert drop_prov["journal"]["source"] == "manual"


def test_notes_manual_protection_exact_undo_and_tags_source(tmp_path, env):
    cfg, db, store = env
    # --- manual keep notes are never appended over ---
    a = _paper(db, "keep-manual")
    b = _paper(db, "drop1")
    db.set_field(a, "notes", "manual keep note", "manual", 1.0)
    db.set_field(b, "notes", "drop note", "manual", 1.0)
    mid = db.merge_papers(a, b)["merge_log_id"]
    assert db.paper_row(a)["notes"] == "manual keep note"
    snap = json.loads(_snapshot_row(db, mid)["snapshot"])
    assert snap["keep"]["notes_applied"] is False
    assert snap["keep"]["notes_after"] == "manual keep note"
    db.undo_merge(mid)
    assert db.paper_row(a)["notes"] == "manual keep note"

    # --- non-manual keep: append, exact-match undo restores before ---
    c = _paper(db, "keep-auto")
    d = _paper(db, "drop2")
    db.set_field(c, "notes", "base", "filename", 0.55)
    db.set_field(d, "notes", "extra", "manual", 1.0)
    mid2 = db.merge_papers(c, d)["merge_log_id"]
    merged = db.paper_row(c)["notes"]
    assert merged == "base\n[merged from drop2] extra"
    # later edit prevents notes rollback
    db._conn.execute("UPDATE papers SET notes=? WHERE id=?", (merged + "!", c))
    db._conn.commit()
    db.undo_merge(mid2)
    assert db.paper_row(c)["notes"] == merged + "!"

    # --- unmofified notes restore exactly ---
    e = _paper(db, "keep-clean")
    f = _paper(db, "drop3")
    db.set_field(f, "notes", "suffix only", "manual", 1.0)
    mid3 = db.merge_papers(e, f)["merge_log_id"]
    assert db.paper_row(e)["notes"] == "[merged from drop3] suffix only"
    db.undo_merge(mid3)
    assert db.paper_row(e)["notes"] == ""

    # --- tags source: remove + manual re-add is preserved on undo ---
    g = _paper(db, "keep-tags")
    h = _paper(db, "drop-tags")
    db.add_tag(g, "keep-tag")
    db.add_tag(h, "drop-tag")
    db.add_tag(h, "merge-only")
    db.add_tag(h, "shared-tag")
    db.add_tag(g, "shared-tag")
    mid4 = db.merge_papers(g, h)["merge_log_id"]
    tr = {t["name"]: t for t in db._tag_records(db._conn, g)}
    assert tr["drop-tag"]["source"] == "merge"
    assert tr["drop-tag"]["source_ref"] == f"merge_log:{mid4}"
    assert tr["merge-only"]["source"] == "merge"
    assert tr["shared-tag"]["source"] == "manual"   # existed before merge
    # user removes one merge-added tag then re-adds it manually
    db.remove_tag(g, "drop-tag")
    db.add_tag(g, "drop-tag")
    assert {t["name"]: t for t in db._tag_records(db._conn, g)}[
        "drop-tag"]["source"] == "manual"
    db.undo_merge(mid4)
    after_tags = {t["name"]: t for t in db._tag_records(db._conn, g)}
    # manually re-added tag is preserved, untouched merge-owned tag removed
    assert "drop-tag" in after_tags and after_tags["drop-tag"]["source"] == "manual"
    assert "merge-only" not in after_tags
    assert "shared-tag" in after_tags
    # drop paper tags restored with their original sources (manual), global rows exist
    drop_tags = {t["name"]: t for t in db._tag_records(db._conn, h)}
    assert set(drop_tags) == {"drop-tag", "merge-only", "shared-tag"}
    assert all(t["source"] == "manual" for t in drop_tags.values())
    assert db._conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] >= 3


def test_link_rules_rename_demote_skip_superseded_and_undo_conflict(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep"); b = _paper(db, "drop")
    keep_pdf = store.upload_pdf(paper_id=a, filename="Paper.PDF",
                                data=b"%PDF-1.4 keep A", idempotency_key="k-pdf")
    old_b = store.upload_pdf(paper_id=b, filename="paper.pdf",
                             data=b"%PDF-1.4 old B", idempotency_key="d-pdf-1")
    new_b = store.upload_pdf(paper_id=b, filename="paper.pdf",
                             data=b"%PDF-1.4 active C", idempotency_key="d-pdf-2")
    same = store.upload_pdf(paper_id=b, filename="same.pdf",
                            reuse_asset_id=keep_pdf["asset_id"], replace=False,
                            idempotency_key="d-pdf-same")
    md_a = store.md_reconvert(paper_id=a, idempotency_key="k-md",
                              md_text="# K\n\nkeepMdMarker")
    md_b = store.md_reconvert(paper_id=b, idempotency_key="d-md",
                              md_text="# D\n\ndropMdMarker")
    assert old_b["link_id"] != new_b["link_id"]
    old_row = dict(db._conn.execute(
        "SELECT * FROM paper_assets WHERE link_id=?",
        (old_b["link_id"],)).fetchone())
    assert old_row["status"] == "superseded" and old_row["role"] == "previous"
    legacy_before = db._conn.execute(
        "SELECT COUNT(*) FROM files_legacy").fetchone()[0]
    assets_before = db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]

    res = db.merge_papers(a, b)
    assert res["files_moved"] == 2          # active pdf C + md; old/same not moved
    assert res["files_skipped_same_sha"] == 1
    assert ("paper.pdf", "paper.2.pdf") in [tuple(x) for x in res["relpath_renamed"]]
    mid = res["merge_log_id"]
    # moved pdf demoted to supplement, renamed with casefold collision handling
    mv_pdf = dict(db._conn.execute(
        "SELECT * FROM paper_assets WHERE link_id=?", (new_b["link_id"],)).fetchone())
    assert mv_pdf["paper_id"] == a and mv_pdf["role"] == "supplement"
    assert mv_pdf["rel_path"] == "paper.2.pdf"
    assert mv_pdf["asset_id"] == new_b["asset_id"]
    assert mv_pdf["search_enabled"] == 0 and mv_pdf["status"] == "indexed"
    assert mv_pdf["created_at"] == dict(db._conn.execute(
        "SELECT created_at FROM paper_assets WHERE link_id=?",
        (new_b["link_id"],)).fetchone())["created_at"]
    # moved md also demoted (keep already had md primary) but search stays on
    mv_md = dict(db._conn.execute(
        "SELECT * FROM paper_assets WHERE link_id=?", (md_b["link_id"],)).fetchone())
    assert mv_md["paper_id"] == a and mv_md["role"] == "supplement"
    assert mv_md["search_enabled"] == 1
    # superseded/previous and skipped links were NOT moved and were removed
    # with the dropped paper (cascade), but assets/files_legacy remain
    assert db._conn.execute("SELECT 1 FROM paper_assets WHERE link_id IN (?,?)",
                            (old_b["link_id"], same["link_id"])).fetchone() is None
    assert db._conn.execute("SELECT 1 FROM assets WHERE asset_id=?",
                            (old_b["asset_id"],)).fetchone() is not None
    assert db._conn.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
    assert db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == assets_before
    # merged body includes both active md links
    assert db.search("keepMdMarker") == [a]
    assert db.search("dropMdMarker") == [a]
    snap = json.loads(_snapshot_row(db, mid)["snapshot"])
    by_id = {l["link_id"]: l for l in snap["drop"]["links"]}
    assert by_id[new_b["link_id"]]["moved"] is True
    assert by_id[new_b["link_id"]]["moved_rel_path"] == "paper.2.pdf"
    assert by_id[md_b["link_id"]]["moved"] is True
    assert by_id[old_b["link_id"]]["moved"] is False
    assert by_id[same["link_id"]]["moved"] is False
    assert len(snap["keep"]["moved_links"]) == 2

    # modifying a moved link after merge -> conflict 409, retryable
    db._conn.execute("UPDATE paper_assets SET rel_path='changed.pdf' WHERE link_id=?",
                     (new_b["link_id"],))
    db._conn.commit()
    with pytest.raises(ValueError) as ei:
        db.undo_merge(mid)
    assert "modified after merge" in str(ei.value)
    assert _snapshot_row(db, mid)["undone"] == 0
    assert db.paper_row(b) is None
    assert db._conn.execute(
        "SELECT paper_id FROM paper_assets WHERE link_id=?",
        (new_b["link_id"],)).fetchone()[0] == a
    db._conn.execute("UPDATE paper_assets SET rel_path='paper.2.pdf' WHERE link_id=?",
                     (new_b["link_id"],))
    db._conn.commit()
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    # exact links restored on both sides
    drop_links = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (b,))]
    assert [l["link_id"] for l in drop_links] == sorted(
        [old_b["link_id"], new_b["link_id"], same["link_id"], md_b["link_id"]])
    restored = {l["link_id"]: l for l in drop_links}
    assert restored[old_b["link_id"]]["status"] == "superseded"
    assert restored[old_b["link_id"]]["role"] == "previous"
    assert restored[new_b["link_id"]]["role"] == "primary"
    assert restored[new_b["link_id"]]["rel_path"] == "paper.pdf"
    assert restored[md_b["link_id"]]["role"] == "primary"
    keep_links = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (a,))]
    assert [l["link_id"] for l in keep_links] == [keep_pdf["link_id"], md_a["link_id"]]
    assert db.search("keepMdMarker") == [a]
    assert db.search("dropMdMarker") == [b]
    assert db._conn.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0] == legacy_before
    assert db._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == assets_before

    # moved link deleted after merge -> conflict 409 (never resurrected)
    res2 = db.merge_papers(a, b)
    mid2 = res2["merge_log_id"]
    db._conn.execute("DELETE FROM paper_assets WHERE link_id=?", (new_b["link_id"],))
    db._conn.commit()
    with pytest.raises(ValueError) as ei2:
        db.undo_merge(mid2)
    assert "deleted after merge" in str(ei2.value)
    assert _snapshot_row(db, mid2)["undone"] == 0
    assert db._conn.execute("SELECT 1 FROM paper_assets WHERE link_id=?",
                            (new_b["link_id"],)).fetchone() is None
    assert db.paper_row(b) is None


def test_undo_conflicts_groups_ai_outputs_links_are_409_and_retryable(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep"); b = _paper(db, "drop")
    db.save_ai_output(b, "summarize", "AI orig", "m")
    ai_id = int(db._conn.execute(
        "SELECT id FROM ai_outputs WHERE paper_id=?", (b,)).fetchone()[0])
    gid = db.create_group("G")
    db.group_add_papers(gid, [b])
    keep_pdf = store.upload_pdf(paper_id=a, filename="k.pdf",
                                data=b"%PDF-1.4 keep", idempotency_key="k-p")
    same = store.upload_pdf(paper_id=b, filename="same.pdf",
                            reuse_asset_id=keep_pdf["asset_id"], replace=False,
                            idempotency_key="d-same")
    mid = db.merge_papers(a, b)["merge_log_id"]
    snap = json.loads(_snapshot_row(db, mid)["snapshot"])
    assert snap["drop"]["ai_outputs"][0]["id"] == ai_id
    assert snap["drop"]["groups"] == [gid]
    legacy_links = [l["link_id"] for l in snap["drop"]["links"]]
    assert legacy_links == [same["link_id"]]

    # 1) deleted group -> conflict
    db.delete_group(gid)
    with pytest.raises(ValueError) as e1:
        db.undo_merge(mid)
    assert "group" in str(e1.value)
    assert _snapshot_row(db, mid)["undone"] == 0
    # recreate the same group id for retry
    db._conn.execute(
        "INSERT INTO groups(id, name, kind, criteria, created_at) "
        "VALUES(?, 'G', 'manual', '{}', '2026-01-01T00:00:00+00:00')", (gid,))
    db._conn.commit()

    # 2) ai_outputs id conflict -> conflict
    db._conn.execute(
        "INSERT INTO ai_outputs(id, paper_id, kind, content, model, created_at) "
        "VALUES(?, ?, 'summarize', 'conflict', 'x', 't')", (ai_id, a))
    db._conn.commit()
    with pytest.raises(ValueError) as e2:
        db.undo_merge(mid)
    assert "ai_outputs" in str(e2.value)
    assert _snapshot_row(db, mid)["undone"] == 0
    db._conn.execute("DELETE FROM ai_outputs WHERE id=? AND paper_id=?", (ai_id, a))
    db._conn.commit()

    # 3) non-moved link_id already used -> conflict
    db._conn.execute(
        "INSERT INTO paper_assets(link_id, legacy_file_id, paper_id, asset_id, "
        "role, search_enabled, status, rel_path, created_at) "
        "SELECT ?, NULL, ?, asset_id, 'supplement', 0, 'indexed', 'conflict.pdf', "
        "created_at FROM paper_assets WHERE link_id=?",
        (same["link_id"], a, keep_pdf["link_id"]))
    db._conn.commit()
    with pytest.raises(ValueError) as e3:
        db.undo_merge(mid)
    assert "link id" in str(e3.value)
    assert _snapshot_row(db, mid)["undone"] == 0
    assert db.paper_row(b) is None
    db._conn.execute("DELETE FROM paper_assets WHERE link_id=?", (same["link_id"],))
    db._conn.commit()

    # 4) all conflicts removed -> retry succeeds
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    assert db._conn.execute(
        "SELECT content FROM ai_outputs WHERE id=? AND paper_id=?",
        (ai_id, b)).fetchone()[0] == "AI orig"
    assert b in db.group_paper_ids(gid)
    assert db._conn.execute(
        "SELECT 1 FROM paper_assets WHERE link_id=? AND paper_id=?",
        (same["link_id"], b)).fetchone() is not None


def test_merge_and_undo_rollback_on_mid_transaction_failures(tmp_path, env, monkeypatch):
    cfg, db, store = env
    # ---- merge failure after links/tags/fields/deletion, before snapshot ---
    a = _paper(db, "keep"); b = _paper(db, "drop")
    db.set_field(a, "title", "K", "manual", 1.0)
    db.set_field(b, "journal", "J", "manual", 1.0)
    db.add_tag(b, "tag1")
    _attach_md(tmp_path, db, a, "ka", "keepBodyMarker")
    _attach_md(tmp_path, db, b, "kb", "dropBodyMarker")
    db.reindex_fts(a); db.reindex_fts(b)
    keep_before = db.paper_row(a)
    drop_before = db.paper_row(b)
    keep_links_before = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (a,))]
    drop_links_before = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (b,))]
    fts_before = [dict(r) for r in db._conn.execute(
        "SELECT papers_id, title, journal, md_body FROM papers_fts ORDER BY papers_id")]
    jobs_before = db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    merges_before = db._conn.execute("SELECT COUNT(*) FROM merge_log").fetchone()[0]
    real_rebuild = indexing.rebuild_body_in_tx

    def boom(store_, c, paper_id):
        raise sqlite3.OperationalError("injected merge rebuild failure")
    monkeypatch.setattr(indexing, "rebuild_body_in_tx", boom)
    with pytest.raises(sqlite3.OperationalError):
        db.merge_papers(a, b)
    monkeypatch.setattr(indexing, "rebuild_body_in_tx", real_rebuild)
    assert db.paper_row(a) == keep_before and db.paper_row(b) == drop_before
    assert [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (a,))] == keep_links_before
    assert [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets WHERE paper_id=? ORDER BY link_id", (b,))] == drop_links_before
    assert [dict(r) for r in db._conn.execute(
        "SELECT papers_id, title, journal, md_body FROM papers_fts ORDER BY papers_id")] == fts_before
    assert db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == jobs_before
    assert db._conn.execute("SELECT COUNT(*) FROM merge_log").fetchone()[0] == merges_before
    assert {t["name"] for t in db._tag_records(db._conn, a)} == set()
    assert db.search("dropBodyMarker") == [b]
    assert not db._conn.in_transaction

    # ---- undo failure while rebuilding the restored dropped paper ---------
    mid = db.merge_papers(a, b)["merge_log_id"]
    merged_keep = db.paper_row(a)
    merged_links = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets ORDER BY link_id")]
    merged_fts = [dict(r) for r in db._conn.execute(
        "SELECT papers_id, title, journal, md_body FROM papers_fts ORDER BY papers_id")]
    merged_jobs = db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    merged_pis = [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_index_status ORDER BY paper_id")]
    snap_before = _snapshot_row(db, mid)["snapshot"]
    calls = {"n": 0}

    def fail_second(store_, c, paper_id):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise sqlite3.OperationalError("injected undo rebuild failure")
        return real_rebuild(store_, c, paper_id)
    monkeypatch.setattr(indexing, "rebuild_body_in_tx", fail_second)
    with pytest.raises(sqlite3.OperationalError):
        db.undo_merge(mid)
    monkeypatch.setattr(indexing, "rebuild_body_in_tx", real_rebuild)
    assert db.paper_row(b) is None and db.paper_row(a) == merged_keep
    assert [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_assets ORDER BY link_id")] == merged_links
    assert [dict(r) for r in db._conn.execute(
        "SELECT papers_id, title, journal, md_body FROM papers_fts ORDER BY papers_id")] == merged_fts
    assert [dict(r) for r in db._conn.execute(
        "SELECT * FROM paper_index_status ORDER BY paper_id")] == merged_pis
    assert db._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == merged_jobs
    assert _snapshot_row(db, mid)["undone"] == 0
    assert _snapshot_row(db, mid)["snapshot"] == snap_before
    assert {t["name"] for t in db._tag_records(db._conn, a)} == {"tag1"}
    assert db.search("dropBodyMarker") == [a]
    assert not db._conn.in_transaction
    # retry succeeds cleanly
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    assert db.search("dropBodyMarker") == [b]
    assert db.search("keepBodyMarker") == [a]


def test_v1_database_blocks_merge_and_undo(tmp_path):
    from lithub.migrations import create_v1_database
    path = tmp_path / "legacy.db"
    db = open_test_db(create_v1_database(path))
    assert not db.is_v2
    try:
        a, _ = db.upsert_paper("A")
        b, _ = db.upsert_paper("B")
        with pytest.raises(ValueError) as e1:
            db.merge_papers(a, b)
        assert "schema v2" in str(e1.value)
        with pytest.raises(ValueError) as e2:
            db.undo_merge(1)
        assert "schema v2" in str(e2.value)
        assert db._conn.execute("SELECT COUNT(*) FROM merge_log").fetchone()[0] == 0
        assert db.paper_row(a) is not None and db.paper_row(b) is not None
        assert not db._conn.in_transaction
    finally:
        db.close()



def test_snapshot_merge_log_id_must_match_merge_log_row(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep"); b = _paper(db, "drop")
    db.add_tag(b, "tag-for-ref")
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    snap = json.loads(row["snapshot"])
    assert snap["merge_log_id"] == mid
    with pytest.raises(ValueError) as ev:
        merge_snapshot.validate_snapshot(
            {**snap, "merge_log_id": 999}, merge_log_row=row)
    assert "merge_log_id" in str(ev.value)
    # row without id is invalid too
    row_no_id = {k: v for k, v in row.items() if k != "id"}
    with pytest.raises(ValueError):
        merge_snapshot.validate_snapshot(snap, merge_log_row=row_no_id)
    # tampered snapshot with recomputed canonical hash must still be rejected
    bad = json.loads(row["snapshot"])
    bad["merge_log_id"] = 999
    text = _canonical(bad)
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    db._conn.execute(
        "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
        (text, sha, mid))
    db._conn.commit()
    row2 = {**row, "snapshot": text, "snapshot_sha256": sha}
    with pytest.raises(ValueError) as el:
        merge_snapshot.load_merge_snapshot(text, row2)
    assert "merge_log_id" in str(el.value)
    with pytest.raises(ValueError):
        db.undo_merge(mid)
    assert _snapshot_row(db, mid)["undone"] == 0
    assert db.paper_row(b) is None and db.paper_row(a) is not None
    # restoring the original row allows undo again
    db._conn.execute(
        "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
        (row["snapshot"], row["snapshot_sha256"], mid))
    db._conn.commit()
    assert db.undo_merge(mid)["restored_paper_id"] == b


def test_legacy_v2a1_migrator_strict_types(tmp_path, env):
    import copy
    cfg, db, store = env
    a = _paper(db, "keep"); b = _paper(db, "drop")
    db.set_field(b, "journal", "J", "manual", 1.0)
    db.add_tag(b, "legacy-tag")
    _attach_md(tmp_path, db, b, "legmd", "legacyStrictMarker")
    db.reindex_fts(b)
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    base = _to_legacy_v2a1(json.loads(row["snapshot"]))
    valid = copy.deepcopy(base)
    norm = merge_snapshot.migrate_legacy_v2a1(valid, merge_log_row=row)
    assert norm["drop"]["authors"] == base["drop"]["authors"]
    assert norm["keep"]["authors_before"] == base["keep"]["authors_before"]
    assert norm["drop"]["groups"] == base["drop"]["groups"]
    with_authors = copy.deepcopy(base)
    with_authors["drop"]["authors"] = ["Alice", "Bob"]
    with_authors["keep"]["authors_before"] = ["Keep Author"]
    norm_a = merge_snapshot.migrate_legacy_v2a1(with_authors, merge_log_row=row)
    assert norm_a["drop"]["authors"] == ["Alice", "Bob"]
    assert norm_a["keep"]["authors_before"] == ["Keep Author"]

    def _reject(mutate, label):
        bad = copy.deepcopy(base)
        mutate(bad)
        with pytest.raises(ValueError) as ei:
            merge_snapshot.migrate_legacy_v2a1(bad, merge_log_row=row)
        assert isinstance(ei.value, merge_snapshot.MergeSnapshotError), label

    _reject(lambda o: o["drop"].__setitem__("authors", "Alice"),
            "drop.authors str")
    _reject(lambda o: o["drop"].__setitem__("authors", [123]),
            "drop.authors int item")
    _reject(lambda o: o["drop"].__setitem__("authors", ["A", "A"]),
            "drop.authors duplicates")
    _reject(lambda o: o["keep"].__setitem__("authors_before", "Bob"),
            "keep.authors_before str")
    _reject(lambda o: o["keep"].__setitem__("authors_before", [None]),
            "keep.authors_before None item")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("search_enabled", "1"),
            "search_enabled str")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("search_enabled", True),
            "search_enabled bool")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("search_enabled", 2),
            "search_enabled 2")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("search_enabled", 1.0),
            "search_enabled float")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("size", "10"),
            "link size str")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("link_id", "1"),
            "link_id str")
    _reject(lambda o: o["drop"]["files"][0].__setitem__("moved", "yes"),
            "moved str")
    _reject(lambda o: o["drop"].__setitem__("groups", ["1"]),
            "groups str item")
    _reject(lambda o: o["drop"].__setitem__("groups", [True]),
            "groups bool")
    _reject(lambda o: o["drop"].__setitem__("groups", [0]),
            "groups zero")
    _reject(lambda o: o["drop"].__setitem__("body", 123), "drop.body int")
    _reject(lambda o: o["keep"].__setitem__("body_before", 123),
            "keep.body_before int")
    _reject(lambda o: o["keep"].__setitem__("notes_before", 123),
            "keep.notes_before int")
    _reject(lambda o: o["keep"].__setitem__("notes_after", 123),
            "keep.notes_after int")

    def bad_skip(o):
        o["drop"]["skip"] = {
            "paper_id": "1", "kind": "no_access", "reason": "r",
            "source": "human", "created_at": "t", "updated_at": "t"}
    _reject(bad_skip, "skip paper_id str")

    def bad_fill_field(o):
        if o["keep"]["fill_records"]:
            o["keep"]["fill_records"][0]["field"] = 123
    _reject(bad_fill_field, "fill field int")


def test_fill_record_strict_types_and_snapshot_load(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep"); b = _paper(db, "drop")
    db.set_field(b, "year", 2020, "manual", 1.0)
    db.set_field(b, "journal", "J", "manual", 1.0)
    db.set_field(b, "authors", ["Alice"], "manual", 1.0)
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    snap = json.loads(row["snapshot"])
    records = {r["field"]: r for r in snap["keep"]["fill_records"]}
    merge_snapshot.validate_fill_record(records["journal"], "journal")
    merge_snapshot.validate_fill_record(records["year"], "year")
    merge_snapshot.validate_fill_record(records["authors"], "authors")

    # non-year TEXT fields must be strings; 123 / True / float are rejected
    journal = records["journal"]
    for bad_val, bad_prov in ((123, "123"), (True, "True"), (1.5, "1.5"),
                              (None, "None")):
        bad = {**journal, "written_value": bad_val,
               "written_provenance_value": bad_prov}
        with pytest.raises(ValueError):
            merge_snapshot.validate_fill_record(bad, "journal")
    # year must be int (bool/str/float rejected)
    year = records["year"]
    for bad_val, bad_prov in ((True, "True"), ("2020", "2020"),
                              (2020.0, "2020.0")):
        bad = {**year, "written_value": bad_val,
               "written_provenance_value": bad_prov}
        with pytest.raises(ValueError):
            merge_snapshot.validate_fill_record(bad, "year")
    # authors must be a non-empty list of non-empty strings
    authors = records["authors"]
    for bad_val, bad_prov in (("Alice", "Alice"), ([""], '[""]'),
                              ([], "[]"), ([1], "[1]")):
        bad = {**authors, "written_value": bad_val,
               "written_provenance_value": bad_prov}
        with pytest.raises(ValueError):
            merge_snapshot.validate_fill_record(bad, "authors")
    # tampered stored snapshot with int journal written_value is rejected
    t = json.loads(row["snapshot"])
    for rec in t["keep"]["fill_records"]:
        if rec["field"] == "journal":
            rec["written_value"] = 123
            rec["written_provenance_value"] = "123"
    txt = _canonical(t)
    db._conn.execute(
        "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
        (txt, hashlib.sha256(txt.encode("utf-8")).hexdigest(), mid))
    db._conn.commit()
    with pytest.raises(ValueError):
        db.undo_merge(mid)
    assert _snapshot_row(db, mid)["undone"] == 0
    assert db.paper_row(b) is None


def test_undo_restores_dropped_status_columns_exactly(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep-status")
    b = _paper(db, "drop-status")
    # statuses set explicitly without backing links must be restored verbatim
    db.set_status(b, pdf_status="available", md_status="available")
    before = db.paper_row(b)
    mid = db.merge_papers(a, b)["merge_log_id"]
    u = db.undo_merge(mid)
    assert u["restored_paper_id"] == b
    after = db.paper_row(b)
    assert after == before
    assert after["pdf_status"] == "available"
    assert after["md_status"] == "available"


def test_snapshot_validator_rejects_internal_field_contradictions(tmp_path, env):
    cfg, db, store = env
    a = _paper(db, "keep-consistency")
    b = _paper(db, "drop-consistency")
    db.set_field(a, "doi", "10.1000/keep-doi", "manual", 1.0)
    db.set_field(b, "journal", "Drop Journal", "manual", 1.0)
    db.set_field(b, "authors", ["Drop Author"], "manual", 1.0)
    db.set_field(b, "notes", "drop notes", "manual", 1.0)
    mid = db.merge_papers(a, b)["merge_log_id"]
    row = _snapshot_row(db, mid)
    raw = row["snapshot"]
    snap = json.loads(raw)
    merge_snapshot.validate_snapshot(snap, merge_log_row=row)
    recs = {r["field"]: r for r in snap["keep"]["fill_records"]}
    assert "journal" in recs and "authors" in recs
    assert recs["journal"]["old_doi_normalized"] == snap["keep"]["row_before"]["doi_normalized"]

    def reject(mutate, label):
        bad = json.loads(raw)
        mutate(bad)
        txt = _canonical(bad)
        sha = hashlib.sha256(txt.encode("utf-8")).hexdigest()
        with pytest.raises(ValueError):
            merge_snapshot.validate_snapshot(
                bad, merge_log_row=row, merge_log_id=mid)
        with pytest.raises(ValueError):
            merge_snapshot.load_merge_snapshot(
                txt, {**row, "snapshot": txt, "snapshot_sha256": sha})
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
            (txt, sha, mid))
        db._conn.commit()
        with pytest.raises(ValueError):
            db.undo_merge(mid)
        assert _snapshot_row(db, mid)["undone"] == 0
        assert db.paper_row(b) is None
        db._conn.execute(
            "UPDATE merge_log SET snapshot=?, snapshot_sha256=? WHERE id=?",
            (raw, row["snapshot_sha256"], mid))
        db._conn.commit()

    def tamper_old_value(d):
        for rec in d["keep"]["fill_records"]:
            if rec["field"] == "journal":
                rec["old_value"] = "TAMPERED_OLD"
    reject(tamper_old_value, "old_value")

    def tamper_notes_before(d):
        d["keep"]["notes_before"] = "TAMPERED_NOTES"
    reject(tamper_notes_before, "notes_before")

    def tamper_old_doi(d):
        for rec in d["keep"]["fill_records"]:
            if rec["field"] == "journal":
                rec["old_doi_normalized"] = "bogus"
    reject(tamper_old_doi, "old_doi_normalized")

    def tamper_old_authors(d):
        for rec in d["keep"]["fill_records"]:
            if rec["field"] == "authors":
                rec["old_value"] = ["TAMPERED_AUTHOR"]
    reject(tamper_old_authors, "old_authors")

    def tamper_notes_applied(d):
        d["keep"]["notes_applied"] = False
    reject(tamper_notes_applied, "notes_applied")

    # valid snapshot still undoes cleanly
    assert db.undo_merge(mid)["restored_paper_id"] == b
