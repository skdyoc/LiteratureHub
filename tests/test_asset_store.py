"""2.0-a.1 AssetStore, path rules and files-view compatibility tests.

Every test uses pytest ``tmp_path`` / the isolated ``client`` fixture; the
real data/ directory is never opened.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from lithub import pathnorm
from lithub.asset_store import (AssetConflict, AssetIdempotencyConflict,
                                AssetStore, AssetValidationError)
from lithub.config import Config
from conftest import open_test_db


@pytest.fixture()
def env(tmp_path: Path, db):
    cfg = Config.load(tmp_path)
    return cfg, db, AssetStore(cfg, db)


def _paper(db, folder="p1"):
    pid, _ = db.upsert_paper(folder, import_root="test")
    return pid


def _counts(db):
    c = db._conn
    return {
        "assets": c.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
        "links": c.execute("SELECT COUNT(*) FROM paper_assets").fetchone()[0],
        "origins": c.execute("SELECT COUNT(*) FROM asset_origins").fetchone()[0],
        "components": c.execute("SELECT COUNT(*) FROM asset_components").fetchone()[0],
        "ops": c.execute("SELECT COUNT(*) FROM asset_operations").fetchone()[0],
    }


# --------------------------------------------------------------- path rules

@pytest.mark.parametrize("bad", [
    "",
    "/abs/file.pdf",
    "\\\\server\\share\\x.pdf",
    "C:\\x.pdf",
    "C:relative.pdf",
    "images/../x.png",
    "images/./x.png",
    "images//x.png",
    "images/x.png/",
    "images/CON.png",
    "images/con",
    "images/LPT9.tar.gz",
    "images/COM1.pdf",
    "images/a:b.png",
    "images/a?b.png",
    "images/a*b.png",
    "images/a\"b.png",
    "images/a<b.png",
    "images/a|b.png",
    "images/a\x00b.png",
    "images/a\x1fb.png",
    "images/a\x7fb.png",
    "images/...",
    "images/ . ",
])
def test_normalize_rel_path_rejects_windows_unsafe_names(bad):
    with pytest.raises(pathnorm.PathValidationError):
        pathnorm.normalize_rel_path(bad)


def test_normalize_rel_path_nfc_posix_trailing_and_path_key():
    assert pathnorm.normalize_rel_path("images\\Fig 1.. .PNG") == "images/Fig 1.. .PNG"
    assert pathnorm.normalize_rel_path("images/Fig1.PNG. ") == "images/Fig1.PNG"
    nfc = pathnorm.normalize_rel_path("images/e\u0301.png")
    assert nfc == "images/\u00e9.png"
    assert pathnorm.normalize_rel_path("images/É.PNG") == "images/É.PNG"
    # Windows case folding collides Fig1.PNG / fig1.png and NFC/NFD and ß/SS
    assert pathnorm.path_key("images/Fig1.PNG") == pathnorm.path_key("images/fig1.png")
    assert pathnorm.path_key(nfc) == pathnorm.path_key("images/\u00e9.png")
    assert pathnorm.path_key("images/Straße.png") == pathnorm.path_key("images/STRASSE.png")
    # explicit collision helper refuses both casefold and trailing-dot merges
    with pytest.raises(pathnorm.PathCollisionError):
        pathnorm.check_path_collisions(["images/Fig1.PNG", "images/fig1.png"])
    with pytest.raises(pathnorm.PathCollisionError):
        pathnorm.check_path_collisions(["images/foo.png", "images/foo.png. "])
    with pytest.raises(pathnorm.PathCollisionError):
        pathnorm.check_path_collisions(["images/e\u0301.png", "images/\u00e9.png"])


def test_normalize_rel_path_utf16_component_limit_does_not_split_surrogate():
    # 256 ASCII code units is > 255 limit
    with pytest.raises(pathnorm.PathValidationError):
        pathnorm.normalize_rel_path("images/" + "a" * 256)
    # truncation counts UTF-16 code units: 200 emoji = 400 units, must fit 255
    t = pathnorm.truncate_utf16("😀" * 200, 255)
    assert pathnorm.utf16_len(t) <= 255
    t.encode("utf-16-le")  # no split surrogate pair


def test_config_map_path_prefix_boundary_and_long_unc(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.local.json").write_text(
        '{"path_map": {"F:\\\\data": "D:\\\\mapped", '
        '"\\\\\\\\server\\\\share\\\\papers": "D:\\\\mapped2"}}',
        encoding="utf-8")
    cfg = Config.load(tmp_path)
    # F:\data must rewrite its children, not a sibling F:\database
    assert str(cfg.map_path("F:\\data\\x.pdf")) == str(Path("D:\\mapped\\x.pdf"))
    assert str(cfg.map_path("F:\\database\\x.pdf")).lower() == "f:\\database\\x.pdf"
    assert pathnorm.normalize_abs_path("\\\\?\\UNC\\Server\\Share\\A.PDF") == \
        "//server/share/a.pdf"
    assert pathnorm.normalize_abs_path("\\\\?\\C:\\Data\\X.pdf") == "c:/data/x.pdf"
    from lithub import scanner
    assert str(scanner.longpath("\\\\server\\share\\x")) == \
        "\\\\?\\UNC\\server\\share\\x"


def test_safe_path_rejects_sibling_prefix_escape(tmp_path):
    root = tmp_path / "root"
    sibling = tmp_path / "root2"
    root.mkdir(); sibling.mkdir()
    with pytest.raises(ValueError):
        from lithub import managed_v2 as mv2
        mv2._safe_path(root, "../root2/evil.pdf")


# ------------------------------------------------------------ upload / reuse

def test_upload_idempotency_no_auto_sha_reuse_and_explicit_reuse(env):
    cfg, db, store = env
    p1 = _paper(db, "p1")
    data = b"%PDF-1.4 asset-store upload payload"
    r1 = store.upload_pdf(paper_id=p1, filename="Paper.pdf", data=data,
                          idempotency_key="upload-1")
    assert r1["created"] is True and r1["reused"] is False
    assert r1["storage_rel"] == f"data/library/{r1['asset_id']}.pdf"
    f1 = Path(r1["path"])
    assert f1.is_file() and f1.read_bytes() == data
    assert f1.name == f"{r1['asset_id']}.pdf"
    before = _counts(db)

    # same key + same fingerprint -> exact replay, no new rows/files
    r1b = store.upload_pdf(paper_id=p1, filename="Paper.pdf", data=data,
                           idempotency_key="upload-1")
    assert r1b == r1 and _counts(db) == before
    assert len(list((cfg.root / "data" / "library").glob("*.pdf"))) == 1

    # same key + different fingerprint -> 409, no side effects
    with pytest.raises(AssetIdempotencyConflict) as ei:
        store.upload_pdf(paper_id=p1, filename="Paper.pdf",
                         data=b"%PDF-1.4 DIFFERENT", idempotency_key="upload-1")
    assert ei.value.status_code == 409 and _counts(db) == before

    # same bytes, new key -> NEW asset (never silently reused by sha256)
    r2 = store.upload_pdf(paper_id=p1, filename="Paper-copy.pdf", data=data,
                          idempotency_key="upload-2")
    assert r2["created"] is True and r2["reused"] is False
    assert r2["asset_id"] != r1["asset_id"]
    assert Path(r2["path"]).is_file() and f1.is_file()
    assert _counts(db)["assets"] == before["assets"] + 1
    a_old = db._conn.execute(
        "SELECT role,status FROM paper_assets WHERE link_id=?",
        (r1["link_id"],)).fetchone()
    assert a_old["role"] == "previous" and a_old["status"] == "superseded"

    # explicit reuse_asset_id -> link only, no new asset/file
    p2 = _paper(db, "p2")
    before = _counts(db)
    r3 = store.upload_pdf(paper_id=p2, filename="Shared.pdf",
                          data=data,
                          reuse_asset_id=r2["asset_id"],
                          idempotency_key="upload-reuse")
    assert r3["reused"] is True and r3["asset_id"] == r2["asset_id"]
    assert _counts(db)["assets"] == before["assets"]
    assert _counts(db)["links"] == before["links"] + 1
    # reuse with mismatching content is rejected as 409
    p3 = _paper(db, "p3")
    with pytest.raises(AssetConflict) as ec:
        store.upload_pdf(paper_id=p3, filename="Bad.pdf", data=b"not same",
                         reuse_asset_id=r2["asset_id"],
                         idempotency_key="upload-bad-reuse")
    assert ec.value.status_code == 409


# ------------------------------------------------- five content modification

def test_five_content_modifications_create_new_assets_and_keep_old(env):
    cfg, db, store = env
    pid = _paper(db, "five")
    root = cfg.root

    # 1) upload + replacement (old asset/link/file stay)
    r1 = store.upload_pdf(paper_id=pid, filename="v1.pdf",
                          data=b"%PDF-1.4 upload v1", idempotency_key="up1")
    old_file = Path(r1["path"])
    r2 = store.upload_pdf(paper_id=pid, filename="v2.pdf",
                          data=b"%PDF-1.4 upload v2", idempotency_key="up2")
    assert r2["asset_id"] != r1["asset_id"]
    assert old_file.is_file() and Path(r2["path"]).is_file()

    # 2) redownload (another new asset; previous stays on disk)
    r3 = store.redownload(paper_id=pid, source_path=None,
                          data=b"%PDF-1.4 download v3",
                          source_ref="https://example.org/v3.pdf",
                          idempotency_key="dl1")
    assert r3["asset_id"] not in {r1["asset_id"], r2["asset_id"]}
    assert Path(r3["path"]).is_file() and Path(r2["path"]).is_file()
    # retry with a different temp path but same logical ref/content replays
    tmp1 = root / "tmpA.pdf"; tmp1.write_bytes(b"%PDF-1.4 download v4")
    tmp2 = root / "tmpB.pdf"; tmp2.write_bytes(b"%PDF-1.4 download v4")
    d4 = store.redownload(paper_id=pid, source_path=tmp1,
                          source_ref="https://example.org/v4.pdf",
                          idempotency_key="dl4")
    d4b = store.redownload(paper_id=pid, source_path=tmp2,
                           source_ref="https://example.org/v4.pdf",
                           idempotency_key="dl4")
    assert d4b == d4 and Path(d4["path"]).is_file()

    # 3) Markdown reconversion: new md asset + new image child + component,
    #    old md/image/components kept; a second conversion adds new versions.
    md1 = "# Converted\n\n![](images/Fig1.PNG)\n\nbody one marker"
    m1 = store.md_reconvert(
        paper_id=pid, md_text=md1,
        images={"images\\Fig1.PNG": b"PNG-1"}, idempotency_key="md1")
    assert m1["asset_id"] == m1["md_asset_id"]
    md_file1 = Path(m1["md_path"])
    assert md_file1 == root / "data" / "mineru" / f"{m1['asset_id']}.md"
    assert md_file1.is_file() and md_file1.name == f"{m1['asset_id']}.md"
    img1 = m1["image_assets"][0]
    img_file1 = Path(img1["path"])
    assert img_file1.is_file()
    assert img_file1.parent.name == f"{m1['asset_id']}_images"
    assert img1["relative_path"] == "images/Fig1.PNG"
    assert len(m1["components"]) == 1 and m1["components"][0]["path_key"] == "images/fig1.png"

    md2 = "# Converted\n\n![](images/Fig1.PNG)\n\nbody two marker"
    m2 = store.md_reconvert(
        paper_id=pid, md_text=md2,
        images={"images/Fig1.PNG": b"PNG-2"}, idempotency_key="md2")
    assert m2["asset_id"] != m1["asset_id"]
    assert md_file1.is_file() and Path(m2["md_path"]).is_file()
    assert img_file1.is_file() and Path(m2["image_assets"][0]["path"]).is_file()
    old_md_link = db._conn.execute(
        "SELECT role,status,search_enabled FROM paper_assets WHERE link_id=?",
        (m1["link_id"],)).fetchone()
    assert old_md_link["role"] == "previous" and old_md_link["status"] == "superseded"
    assert old_md_link["search_enabled"] == 0
    # old asset_components row is still there (never deleted)
    assert db._conn.execute(
        "SELECT COUNT(*) FROM asset_components WHERE parent_asset_id=?",
        (m1["asset_id"],)).fetchone()[0] == 1

    # 4) external scan change: referenced in place, unchanged scan is no-op,
    #    changed content creates a new asset and keeps old file in place.
    ext = root / "external" / "note.md"
    ext.parent.mkdir(parents=True)
    ext.write_text("external body v1 marker", encoding="utf-8")
    ob1 = store.observe_file(paper_id=pid, path=ext, kind="md",
                             rel_path="external_note.md",
                             idempotency_key="scan-1")
    assert ob1["created"] is True
    assert ext.is_file() and Path(ob1["path"]) == ext
    assert (root / ob1["storage_rel"]).resolve() == ext.resolve()
    before_assets = _counts(db)["assets"]
    ob2 = store.observe_file(paper_id=pid, path=ext, kind="md",
                             rel_path="external_note.md",
                             idempotency_key="scan-2")
    assert ob2["created"] is False and ob2["unchanged"] is True
    assert ob2["asset_id"] == ob1["asset_id"]
    assert _counts(db)["assets"] == before_assets
    ext.write_text("external body v2 marker", encoding="utf-8")
    ob3 = store.observe_file(paper_id=pid, path=ext, kind="md",
                             rel_path="external_note.md",
                             idempotency_key="scan-3")
    assert ob3["created"] is True and ob3["asset_id"] != ob1["asset_id"]
    assert ext.is_file()  # external original never moved/deleted
    # disappearing file is marked missing, not deleted/guessed
    ext.unlink()
    ob4 = store.observe_file(paper_id=pid, path=ext, kind="md",
                             rel_path="external_note.md",
                             idempotency_key="scan-4")
    assert ob4["missing"] is True and ob4["asset_id"] == ob3["asset_id"]
    assert db._conn.execute("SELECT status FROM assets WHERE asset_id=?",
                            (ob3["asset_id"],)).fetchone()[0] == "missing"

    # 5) manual Markdown edit: changed text -> new md asset; unchanged image
    #    reused only when explicitly listed; changed image -> new child asset.
    base_md = m2  # current md primary
    base_comp = base_md["components"][0]
    edited = "# Edited\n\n![](images/Fig1.PNG)\n\nmanual edit marker"
    me = store.md_edit(
        paper_id=pid, idempotency_key="edit-1", md_text=edited,
        base_asset_id=base_md["asset_id"],
        images={"images/Fig1.PNG": b"PNG-edited"},
        reuse_components=[])
    assert me["asset_id"] != base_md["asset_id"]
    assert Path(me["md_path"]).is_file() and md_file1.is_file()
    assert me["image_assets"][0]["asset_id"] != base_comp["child_asset_id"]

    # explicit reuse keeps the exact child asset id and writes no new image
    reuse_ed = "# Edited reused\n\n![](images/Fig1.PNG)\n\nreuse marker"
    edits_before = _counts(db)
    me2 = store.md_edit(
        paper_id=pid, idempotency_key="edit-2", md_text=reuse_ed,
        base_asset_id=me["asset_id"],
        reuse_components=[me["components"][0]["child_asset_id"]])
    assert me2["asset_id"] != me["asset_id"]
    assert me2["image_assets"][0]["asset_id"] == me["image_assets"][0]["asset_id"]
    assert me2["image_assets"][0]["reused"] is True
    # only the new md asset + md link were added (no new image asset/file)
    assert _counts(db)["assets"] == edits_before["assets"] + 1

    # unsafe markdown image reference is rejected with a validation error and
    # leaves the DB untouched
    snap = _counts(db)
    with pytest.raises(AssetValidationError):
        store.md_edit(paper_id=pid, idempotency_key="edit-bad",
                      md_text="![](images/../evil.png)", base_asset_id=me2["asset_id"])
    assert _counts(db) == snap


def test_markdown_path_collisions_and_reserved_image_names(env):
    cfg, db, store = env
    pid = _paper(db, "collide")
    with pytest.raises(AssetConflict):
        store.md_reconvert(paper_id=pid, idempotency_key="c1",
                           md_text="![](images/Fig1.PNG)\n![](images/fig1.png)",
                           images={"images/Fig1.PNG": b"a",
                                   "images/fig1.png": b"b"})
    with pytest.raises(AssetValidationError):
        store.md_reconvert(paper_id=pid, idempotency_key="c2",
                           md_text="![](images/CON.png)",
                           images={"images/CON.png": b"x"})
    # NFC/NFD collision
    with pytest.raises(AssetConflict):
        store.md_reconvert(paper_id=pid, idempotency_key="c3",
                           md_text="![](images/e\u0301.png)\n![](images/\u00e9.png)",
                           images={"images/e\u0301.png": b"a",
                                   "images/\u00e9.png": b"b"})
    # no new assets/files from the rejected operations
    assert _counts(db)["assets"] == 0


def test_external_scan_attaches_md_image_components(env):
    cfg, db, store = env
    pid = _paper(db, "scan-components")
    root = cfg.root
    md = root / "ext" / "full.md"
    md.parent.mkdir(parents=True)
    md.write_text("# External\n\n![](images/fig1.jpg)\n", encoding="utf-8")
    img = root / "ext" / "images" / "fig1.jpg"
    img.parent.mkdir(parents=True)
    img.write_bytes(b"FIGDATA")
    m = store.observe_file(paper_id=pid, path=md, kind="md",
                           rel_path="full.md", idempotency_key="comp-md")
    i = store.observe_file(paper_id=pid, path=img, kind="image",
                           rel_path="images/fig1.jpg", idempotency_key="comp-img")
    c = db._conn.execute(
        "SELECT parent_asset_id, child_asset_id, relation, relative_path, path_key "
        "FROM asset_components WHERE parent_asset_id=?",
        (m["asset_id"],)).fetchone()
    assert c and c["child_asset_id"] == i["asset_id"]
    assert c["relation"] == "image" and c["relative_path"] == "images/fig1.jpg"
    assert c["path_key"] == "images/fig1.jpg"


def test_search_enabled_toggle_rebuilds_body(env):
    cfg, db, store = env
    pid = _paper(db, "search")
    m = store.md_reconvert(
        paper_id=pid, md_text="# Search\n\nuniqueToggleMarker body",
        images={}, idempotency_key="md-search")
    assert db.search("uniqueToggleMarker") == [pid]
    off = store.set_search_enabled(paper_id=pid, enabled=False,
                                   idempotency_key="toggle-off")
    assert off["search_enabled"] is False
    assert db.search("uniqueToggleMarker") == []
    assert db._conn.execute(
        "SELECT search_enabled FROM paper_assets WHERE link_id=?",
        (m["link_id"],)).fetchone()[0] == 0
    on = store.set_search_enabled(paper_id=pid, enabled=True,
                                  idempotency_key="toggle-on")
    assert on["search_enabled"] is True
    assert db.search("uniqueToggleMarker") == [pid]


def test_owned_files_and_operation_records_are_transactional(env):
    """A failed DB step must not leave orphan asset rows or completed op."""
    cfg, db, store = env
    pid = _paper(db, "tx")
    # Force an operation conflict inside the tx after creating a new file is
    # hard to inject; instead verify failed validation/conflict left no op.
    r = store.upload_pdf(paper_id=pid, filename="a.pdf", data=b"%PDF ok",
                         idempotency_key="ok")
    assert r["created"]
    with pytest.raises(AssetConflict):
        store.upload_pdf(paper_id=pid, filename="a.pdf", data=b"%PDF changed",
                         reuse_asset_id=r["asset_id"],
                         idempotency_key="bad-reuse")
    assert db._conn.execute(
        "SELECT COUNT(*) FROM asset_operations WHERE idempotency_key='bad-reuse'"
    ).fetchone()[0] == 0


def test_unicode_image_markdown_served_case_insensitively(client, tmp_path):
    import lithub.main as m
    from urllib.parse import quote
    pid, _ = m.db.upsert_paper("unicode-image", import_root="test")
    store = AssetStore(m.cfg, m.db)
    md = "# 中文图\n\n![](images/图表.PNG)\n\nunicode body"
    res = store.md_reconvert(paper_id=pid, md_text=md,
                             images={"images/图表.PNG": b"PNGDATA"},
                             idempotency_key="unicode-img")
    assert res["image_assets"][0]["relative_path"] == "images/图表.PNG"
    html = client.get(f"/api/papers/{pid}/markdown").json()["html"]
    assert f"/api/papers/{pid}/images/图表.PNG" in html
    # lookup is path_key (casefold) based, not ASCII NOCASE/exact string
    r = client.get(f"/api/papers/{pid}/images/{quote('图表.png')}")
    assert r.status_code == 200 and r.content == b"PNGDATA"


def test_files_view_readonly_and_api_legacy_fields(client):
    """files is a read-only compatibility view; detail returns both legacy id
    and asset_id/link metadata."""
    import lithub.main as m
    pdf = b"%PDF-1.4 view check"
    r = client.post("/api/import/pdf?enrich=false",
                    files={"files": ("2024_View.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    entry = r.json()["results"][0]
    pid = entry["paper_id"]
    d = client.get(f"/api/papers/{pid}").json()
    f = next(x for x in d["files"] if x["kind"] == "pdf")
    assert f["id"] and f["asset_id"] == entry["asset_id"]
    assert f["legacy_file_id"] is None and f["role"] == "primary"
    assert f["search_enabled"] == 0
    # old compatibility view still exposes the row with old columns
    row = m.db._conn.execute(
        "SELECT id, paper_id, kind, path, rel_path, sha256, size, status "
        "FROM files WHERE paper_id=?", (pid,)).fetchone()
    assert row["id"] == f["id"] and row["kind"] == "pdf"
    for sql in (
        "INSERT INTO files(paper_id,kind,path,rel_path,sha256,size,created_at) "
        "VALUES(1,'pdf','x','x','x',1,'now')",
        "UPDATE files SET status='indexed'",
        "DELETE FROM files",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="read-only legacy view"):
            m.db._conn.execute(sql)


def test_md_edit_without_base_asset_id_is_idempotent(env):
    """Omitted base_asset_id is resolved inside the op; a retry with the same
    idempotency key must replay instead of re-resolving the newly created
    primary and falsely raising 409."""
    cfg, db, store = env
    pid = _paper(db, "edit-idem")
    store.md_reconvert(paper_id=pid, idempotency_key="base-md",
                       md_text="# Base\n\nbase body")
    text = "# Edited\n\nbody2 marker"
    before = _counts(db)
    first = store.md_edit(paper_id=pid, idempotency_key="auto-edit", md_text=text)
    after_first = _counts(db)
    assert first["asset_id"]
    assert after_first["assets"] == before["assets"] + 1
    second = store.md_edit(paper_id=pid, idempotency_key="auto-edit", md_text=text)
    assert second == first
    assert _counts(db) == after_first


def test_write_exclusive_existing_target_conflict_leaves_no_orphans(env, monkeypatch):
    """Pre-existing target path must fail before DB/file side effects."""
    cfg, db, store = env
    pid = _paper(db, "exclusive")
    fixed = "a_" + "9" * 32
    monkeypatch.setattr(store, "_new_asset_id", lambda: fixed)
    library = cfg.root / "data" / "library"
    library.mkdir(parents=True, exist_ok=True)
    target = library / f"{fixed}.pdf"
    target.write_bytes(b"existing asset bytes")
    mtime_before = target.stat().st_mtime_ns
    before = _counts(db)
    with pytest.raises(AssetConflict):
        store.upload_pdf(paper_id=pid, filename="x.pdf",
                         data=b"%PDF-1.4\nnew bytes", idempotency_key="write-collide")
    assert target.read_bytes() == b"existing asset bytes"
    assert target.stat().st_mtime_ns == mtime_before
    assert _counts(db) == before
    assert not list((cfg.root / "data").rglob(".staging-*"))


def test_upload_operation_key_conflict_returns_409(client):
    """HTTP layer maps AssetStore conflicts to their status (409), not 500."""
    pdf = b"%PDF-1.4 idempotency conflict payload"
    r1 = client.post("/api/import/pdf?enrich=false&operation_key=K1",
                     files={"files": ("conflict.pdf", pdf,
                                      "application/pdf")})
    assert r1.status_code == 200, r1.text
    pid1 = r1.json()["results"][0]["paper_id"]
    # same key + same content replays the earlier paper
    r2 = client.post("/api/import/pdf?enrich=false&operation_key=K1",
                     files={"files": ("conflict.pdf", pdf,
                                      "application/pdf")})
    assert r2.status_code == 200, r2.text
    assert r2.json()["results"][0]["paper_id"] == pid1
    # same key + different content is an idempotency conflict
    r3 = client.post("/api/import/pdf?enrich=false&operation_key=K1",
                     files={"files": ("conflict.pdf",
                                      b"%PDF-1.4 different payload",
                                      "application/pdf")})
    assert r3.status_code == 409, r3.text
    body = r3.json()
    assert "AssetIdempotencyConflict" in body["error"]["message"]
    assert body["error"]["code"] == "idempotency_conflict"


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mineru_zip(path: Path, md: str, img: bytes) -> Path:
    import zipfile
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("paper/full.md", md)
        zf.writestr("paper/images/fig.jpg", img)
    return path


def _active_hashes(db, paper_id: int, kind: str) -> list[str]:
    return [r[0] for r in db._conn.execute(
        "SELECT a.sha256 FROM paper_assets pa JOIN assets a "
        "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind=? "
        "AND pa.status<>'superseded' ORDER BY pa.link_id",
        (paper_id, kind)).fetchall()]


def test_content_revert_a_b_a_reactivates_scan_and_compat_upsert(env):
    cfg, db, _store = env
    pid = _paper(db, "revert-scan")
    a, b = b"# A\n\nalpha scan body", b"# B\n\nbeta scan body"
    ext = cfg.root / "external" / "note.md"
    ext.parent.mkdir(parents=True)
    ext.write_bytes(a)
    from lithub.importer import _record_scanned_file
    assert _record_scanned_file(
        db, pid, "md", ext, "note.md", _sha_bytes(a), len(a), "") is True
    assert _record_scanned_file(
        db, pid, "md", ext, "note.md", _sha_bytes(a), len(a), "") is False
    ext.write_bytes(b)
    assert _record_scanned_file(
        db, pid, "md", ext, "note.md", _sha_bytes(b), len(b), "") is True
    ext.write_bytes(a)
    assert _record_scanned_file(
        db, pid, "md", ext, "note.md", _sha_bytes(a), len(a), "") is True
    assets_after_revert = db._conn.execute(
        "SELECT COUNT(*) FROM assets").fetchone()[0]
    assert _record_scanned_file(
        db, pid, "md", ext, "note.md", _sha_bytes(a), len(a), "") is False
    assert db._conn.execute(
        "SELECT COUNT(*) FROM assets").fetchone()[0] == assets_after_revert
    assert _active_hashes(db, pid, "md") == [_sha_bytes(a)]
    view = [r[0] for r in db._conn.execute(
        "SELECT sha256 FROM files WHERE paper_id=? AND kind='md'", (pid,))]
    assert view == [_sha_bytes(a)]

    # legacy compatibility upsert_file: A -> B -> A must reactivate A
    pdf_a, pdf_b = b"%PDF-1.4 compat A", b"%PDF-1.4 compat B"
    pf = cfg.root / "external" / "compat.pdf"
    pf.write_bytes(pdf_a)
    assert db.upsert_file(pid, "pdf", pf, "compat.pdf",
                          _sha_bytes(pdf_a), len(pdf_a), "") is True
    assert db.upsert_file(pid, "pdf", pf, "compat.pdf",
                          _sha_bytes(pdf_a), len(pdf_a), "") is False
    pf.write_bytes(pdf_b)
    assert db.upsert_file(pid, "pdf", pf, "compat.pdf",
                          _sha_bytes(pdf_b), len(pdf_b), "") is False
    pf.write_bytes(pdf_a)
    assert db.upsert_file(pid, "pdf", pf, "compat.pdf",
                          _sha_bytes(pdf_a), len(pdf_a), "") is False
    assert _active_hashes(db, pid, "pdf") == [_sha_bytes(pdf_a)]
    assert db.get_file(pid, "pdf")["sha256"] == _sha_bytes(pdf_a)


def test_content_revert_a_b_a_reactivates_land_pdf_and_mineru(env):
    cfg, db, _store = env
    from lithub import managed_v2 as mv2
    pid = _paper(db, "revert-land")
    dl = cfg.root / "downloads"
    dl.mkdir(parents=True)
    pa = dl / "a.pdf"
    pb = dl / "b.pdf"
    pa.write_bytes(b"%PDF-1.4 land A")
    pb.write_bytes(b"%PDF-1.4 land B")
    p_a1 = mv2.land_pdf(cfg, db, pid, pa)
    assert mv2.land_pdf(cfg, db, pid, pa) == p_a1
    p_b = mv2.land_pdf(cfg, db, pid, pb)
    p_a2 = mv2.land_pdf(cfg, db, pid, pa)
    assert p_a2 != p_b and p_a2 != p_a1
    assert p_a2.is_file() and p_a2.read_bytes() == pa.read_bytes()
    assert mv2.land_pdf(cfg, db, pid, pa) == p_a2
    assert _active_hashes(db, pid, "pdf") == [_sha_bytes(pa.read_bytes())]
    active_pdf_path = db._conn.execute(
        "SELECT a.origin_path FROM paper_assets pa JOIN assets a "
        "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind='pdf' "
        "AND pa.status<>'superseded'", (pid,)).fetchone()[0]
    assert Path(active_pdf_path) == p_a2

    # managed_v2.land_mineru_artifacts: markdown A -> B -> A
    md_a = dl / "a.md"
    md_b = dl / "b.md"
    md_a.write_text("# MD A\n\n![](images/fig.jpg)\n\nbody A", encoding="utf-8")
    md_b.write_text("# MD B\n\n![](images/fig.jpg)\n\nbody B", encoding="utf-8")
    img_a = dl / "img_a" / "fig.jpg"
    img_b = dl / "img_b" / "fig.jpg"
    img_a.parent.mkdir()
    img_b.parent.mkdir()
    img_a.write_bytes(b"IMG-A")
    img_b.write_bytes(b"IMG-B")
    r_a1 = mv2.land_mineru_artifacts(cfg, db, pid, md_a, [img_a])
    r_a1_rep = mv2.land_mineru_artifacts(cfg, db, pid, md_a, [img_a])
    assert r_a1_rep["asset_id"] == r_a1["asset_id"]
    r_b = mv2.land_mineru_artifacts(cfg, db, pid, md_b, [img_b])
    r_a2 = mv2.land_mineru_artifacts(cfg, db, pid, md_a, [img_a])
    assert r_a2["asset_id"] != r_b["asset_id"]
    assert r_a2["asset_id"] != r_a1["asset_id"]
    assert r_a2["md_path"].is_file()
    assert "body A" in r_a2["md_path"].read_text(encoding="utf-8")
    assert mv2.land_mineru_artifacts(cfg, db, pid, md_a,
                                     [img_a])["asset_id"] == r_a2["asset_id"]
    active_md = [r[0] for r in db._conn.execute(
        "SELECT a.sha256 FROM paper_assets pa JOIN assets a "
        "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind='md' "
        "AND pa.status<>'superseded'", (pid,))]
    assert active_md == [_sha_bytes(r_a2["md_path"].read_bytes())]


def test_content_revert_a_b_a_reactivates_finalize_and_convert_md(env, tmp_path):
    cfg, db, _store = env
    from lithub.importer import finalize_mineru_result
    pid = _paper(db, "revert-finalize")
    za = _mineru_zip(tmp_path / "fa.zip",
                     "# Finalize A\n\n![](images/fig.jpg)\n\nbody A", b"FA")
    zb = _mineru_zip(tmp_path / "fb.zip",
                     "# Finalize B\n\n![](images/fig.jpg)\n\nbody B", b"FB")
    managed = tmp_path / "managed-library"
    r_a1 = finalize_mineru_result(za, pid, db, managed, "f")
    r_a1_rep = finalize_mineru_result(za, pid, db, managed, "f")
    assert r_a1_rep["asset_id"] == r_a1["asset_id"]
    r_b = finalize_mineru_result(zb, pid, db, managed, "f")
    r_a2 = finalize_mineru_result(za, pid, db, managed, "f")
    assert r_a2["asset_id"] != r_b["asset_id"]
    assert r_a2["asset_id"] != r_a1["asset_id"]
    assert "body A" in Path(r_a2["md_path"]).read_text(encoding="utf-8")
    assert finalize_mineru_result(za, pid, db, managed, "f")["asset_id"] == \
        r_a2["asset_id"]
    assert _active_hashes(db, pid, "md") == [
        _sha_bytes(Path(r_a2["md_path"]).read_bytes())]


def test_content_revert_a_b_a_reactivates_convert_api(client, tmp_path):
    import lithub.main as m
    pid, _ = m.db.upsert_paper("revert-convert", import_root="test")
    za = _mineru_zip(tmp_path / "ca.zip",
                     "# Convert A\n\n![](images/fig.jpg)\n\nbody convert A",
                     b"CA")
    zb = _mineru_zip(tmp_path / "cb.zip",
                     "# Convert B\n\n![](images/fig.jpg)\n\nbody convert B",
                     b"CB")
    r_a1 = m._land_mineru(za, pid)
    assert m._land_mineru(za, pid)["asset_id"] == r_a1["asset_id"]
    r_b = m._land_mineru(zb, pid)
    r_a2 = m._land_mineru(za, pid)
    assert r_a2["asset_id"] != r_b["asset_id"]
    assert r_a2["asset_id"] != r_a1["asset_id"]
    assert "body convert A" in Path(r_a2["md_path"]).read_text(encoding="utf-8")
    assert m._land_mineru(za, pid)["asset_id"] == r_a2["asset_id"]
    assert _active_hashes(m.db, pid, "md") == [
        _sha_bytes(Path(r_a2["md_path"]).read_bytes())]


def test_md_reconvert_validates_shared_asset_read_failures_and_fans_out(env):
    cfg, db, store = env
    a = _paper(db, "shared-trigger-a")
    b = _paper(db, "shared-trigger-b")
    # X: shared MD asset (primary on B, supplement on A)
    x = store.md_reconvert(paper_id=b, idempotency_key="b-shared-md",
                           md_text="# Shared\n\nsharedTamperedBody")
    y = store.md_reconvert(paper_id=a, idempotency_key="a-primary-md",
                           md_text="# A primary\n\nprimaryBodyA")
    share = store.upload(paper_id=a, kind="md", filename="shared.md",
                         reuse_asset_id=x["asset_id"], replace=False,
                         search_enabled=True, idempotency_key="a-shared-link")
    assert share["asset_id"] == x["asset_id"]
    assert set(db.search("sharedTamperedBody")) == {a, b}
    assert db._conn.execute(
        "SELECT state FROM asset_index_state WHERE asset_id=?",
        (x["asset_id"],)).fetchone()[0] == "indexed"

    # tamper the shared MD file on disk; A still has it as active supplement
    x_path = Path(x["origin_path"])
    x_path.write_bytes(b"# Tampered shared\n\nnot the original bytes")
    res = store.md_reconvert(paper_id=a, idempotency_key="a-reconvert-after",
                             md_text="# New A\n\nnewBodyA")
    assert res["asset_id"] != x["asset_id"]
    assert res["asset_id"] != y["asset_id"]
    # trigger was consumed after the operation committed: shared asset is now
    # error/error and every linked paper was fanned out
    row = db._conn.execute(
        "SELECT status FROM assets WHERE asset_id=?", (x["asset_id"],)).fetchone()
    st = dict(db._conn.execute(
        "SELECT state, error FROM asset_index_state WHERE asset_id=?",
        (x["asset_id"],)).fetchone())
    assert row["status"] == "error"
    assert st["state"] == "error" and st["error"]

    def body_status(pid):
        return db._conn.execute(
            "SELECT body_status FROM paper_index_status WHERE paper_id=?",
            (pid,)).fetchone()[0]
    assert body_status(b) in ("stale", "error")
    assert body_status(a) in ("stale", "error", "partial")
    # B's previous body is preserved; A's new content was indexed partially
    assert "sharedTamperedBody" in db.indexed_body(b)
    assert "newBodyA" in db.indexed_body(a)
    assert not db._conn.in_transaction


def test_asset_store_error_accepts_status_code_and_v1_raises_409(tmp_path):
    from lithub.db import Database
    from lithub.asset_store import AssetStoreError
    e = AssetStoreError("conflict", status_code=409)
    assert isinstance(e, AssetStoreError)
    assert e.status_code == 409 and "conflict" in str(e)

    cfg = Config.load(tmp_path)
    from lithub.migrations import create_v1_database
    v1 = open_test_db(create_v1_database(tmp_path / "legacy-v1.db"))
    try:
        assert v1.is_v2 is False
        store = AssetStore(cfg, v1)
        with pytest.raises(AssetStoreError) as ei:
            store.upload_pdf(paper_id=1, filename="x.pdf",
                             data=b"%PDF-1.4 x", idempotency_key="v1-upload")
        assert ei.value.status_code == 409
        assert "schema v2" in str(ei.value)
    finally:
        v1.close()
