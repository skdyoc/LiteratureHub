"""Phase-5 tests: managed library, removal w/ attachment option, PDF upload
import, groups (manual + smart), inline PDF disposition, batch ops."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest

from conftest import AIP_MD, make_paper, open_test_db

import lithub.main as m
from lithub import managed as mg
from lithub.config import Config


@pytest.fixture()
def hermetic_cfg(tmp_path, monkeypatch):
    """Isolate the managed library root per test (the workspace
    data/library may already hold copies from earlier phases, which would
    legitimately turn 'copied' into 'skipped_same')."""
    cfg = Config.load(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "config.local.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(m, "cfg", cfg)
    yield cfg


def _paper(client, hint):
    return next(p for p in client.get("/api/papers").json() if hint in p["folder"])


def _import(client, papers_root):
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200


# ---------------- managed library: adopt idempotent --------------------------

def test_adopt_idempotent_and_hash_skip(client, papers_root, hermetic_cfg):
    from lithub import managed_v2 as mv2
    _import(client, papers_root)
    pid = _paper(client, "2023_Test_catalyst").get("id")
    r = client.post("/api/library/adopt", json={"paper_ids": [pid]})
    assert r.status_code == 200
    body = r.json()
    # phase-8 v2 stats: title-named copies exist. /api/import already
    # auto-copied them (manage_files=copy), so adopt reports skipped.
    assert body["pdf_copied"] + body["pdf_skipped"] == 1
    assert body["md_copied"] + body["md_skipped"] == 1
    first = mv2.migrate_paper(m.cfg, m.db, pid)
    assert first["pdf"] == "skipped_same" and first["md"] == "skipped_same"
    # title-named copies exist on disk; originals untouched
    assert mv2._managed_pdf_path(m.cfg, m.db, pid).is_file()
    assert mv2._managed_md_path(m.cfg, m.db, pid).is_file()
    # serving still works (managed-first resolution)
    assert client.get(f"/api/papers/{pid}/pdf").status_code == 200
    assert client.get(f"/api/papers/{pid}/markdown").status_code == 200


def test_managed_purge_guard_rejects_escape(tmp_path):
    from lithub.config import Config
    from lithub.db import Database
    cfg = Config.load(tmp_path)
    root = mg.managed_root(cfg).resolve()
    # folder names are sanitized: '..' segments can never climb out
    p = mg.managed_path_for(cfg, "../../evil", "x.pdf")
    assert p.is_relative_to(root)
    # rel_path escapes ARE rejected outright
    try:
        mg.managed_path_for(cfg, "ok", "../../x.pdf")
        raise AssertionError("rel_path escape accepted!")
    except ValueError:
        pass
    # purge only touches inside the root
    db = open_test_db(tmp_path / "t.db")
    pid, _ = db.upsert_paper("normal", import_root="r")
    db.set_field(pid, "title", "T", "filename", 0.5)
    evil = (tmp_path / "data" / "library")
    (evil / "normal").mkdir(parents=True, exist_ok=True)
    (evil / "normal" / "a.pdf").write_bytes(b"x")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep")
    res = mg.purge_managed(cfg, db, pid)
    assert res["files_removed"] == 1 and not (evil / "normal").exists()
    assert outside.exists()  # untouched


# ---------------- removal with attachment option ------------------------------

def test_remove_with_and_without_attachments(client, papers_root, hermetic_cfg):
    """Originals are never deleted; managed copies are purged only with
    delete_managed=true and only when nobody else references the asset."""
    from lithub import managed_v2 as mv2
    _import(client, papers_root)
    pid = _paper(client, "2025_Experimental")["id"]
    client.post("/api/library/adopt", json={"paper_ids": [pid]})
    # imported external files stay in place; no title-named managed copy is
    # fabricated for an existing tree
    mfile = mv2._managed_pdf_path(m.cfg, m.db, pid)
    assert mfile.is_file()
    original = papers_root / "2025_Experimental_heat_transfer_exchanger" / "paper.pdf"
    assert original.is_file()

    # delete WITHOUT attachments: source file stays
    r = client.delete(f"/api/papers/{pid}")
    assert r.status_code == 200 and r.json()["delete_managed"] is False
    assert original.is_file()

    # a genuine upload lives in data/library/{asset_id}.pdf
    pdf = b"%PDF-1.4 upload-managed-copy " + b"u" * 64
    up = client.post("/api/import/pdf?enrich=false",
                     files={"files": ("2024_Managed_upload.pdf", pdf,
                                      "application/pdf")}).json()
    pid2 = up["results"][0]["paper_id"]
    asset_id = up["results"][0]["asset_id"]
    mfile2 = mv2._managed_pdf_path(m.cfg, m.db, pid2)
    assert mfile2.is_file() and mfile2.name == f"{asset_id}.pdf"
    assert mfile2.parent == m.cfg.root / "data" / "library"

    # delete without attachments leaves the managed copy; with attachments
    # removes only that managed copy
    client.delete(f"/api/papers/{pid2}")
    assert mfile2.is_file()
    # re-upload, then delete with attachments
    up2 = client.post("/api/import/pdf?enrich=false",
                      files={"files": ("2024_Managed_upload_2.pdf", pdf,
                                       "application/pdf")}).json()
    pid3 = up2["results"][0]["paper_id"]
    mfile3 = mv2._managed_pdf_path(m.cfg, m.db, pid3)
    assert mfile3.is_file()
    r = client.delete(f"/api/papers/{pid3}?delete_managed=true")
    body = r.json()
    assert body["purged"]["files_removed"] >= 1
    assert not mfile3.exists()
    assert original.is_file()    # source trees are never touched
    job = client.get("/api/jobs").json()[0]
    assert job["kind"] == "remove_paper" and "delete_managed=True" in job["detail"]


def test_batch_delete(client, papers_root):
    _import(client, papers_root)
    ids = [p["id"] for p in client.get("/api/papers").json()][:2]
    r = client.post("/api/papers/delete-batch",
                    json={"paper_ids": ids, "delete_managed": False})
    assert r.status_code == 200
    assert all(not x.get("error") for x in r.json()["results"])
    left = client.get("/api/papers").json()
    assert not any(p["id"] in ids for p in left)


# ---------------- PDF upload import -------------------------------------------

def _upload(client, name, content):
    return client.post("/api/import/pdf?enrich=false",
                       files={"files": (name, io.BytesIO(content),
                                        "application/pdf")})


def test_pdf_upload_import_dedup_and_naming(client, hermetic_cfg):
    pdf = b"%PDF-1.4 " + b"upload-test-bytes"
    r = _upload(client, "2015_Uploaded_paper_analysis.pdf", pdf)
    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert res["status"] == "imported"
    assert res["folder"] == "2015_Uploaded_paper_analysis"
    d = client.get(f"/api/papers/{res['paper_id']}").json()
    assert d["title"] == "Uploaded paper analysis" and d["year"] == 2015
    assert d["pdf_status"] == "available"
    # 2.0: content-addressed asset file data/library/{asset_id}.pdf (no title
    # in the filename, no folder tree); title is display-only metadata
    frow = next(f for f in d["files"] if f["kind"] == "pdf")
    lib_root = m.cfg.root / "data" / "library"
    assert frow["asset_id"] == res["asset_id"]
    assert Path(frow["path"]).parent == lib_root
    assert Path(frow["path"]).name == f"{res['asset_id']}.pdf"
    assert "Uploaded paper analysis" not in Path(frow["path"]).name
    assert not [d2 for d2 in lib_root.iterdir() if d2.is_dir()]
    # served inline
    pr = client.get(f"/api/papers/{res['paper_id']}/pdf")
    assert pr.status_code == 200 and b"upload-test" in pr.content
    assert "inline" in pr.headers.get("content-disposition", "")

    # same bytes again (different operation) -> a NEW asset/link; AssetStore
    # never silently reuses by sha256, and the old file stays on disk
    r2 = _upload(client, "whatever_name.pdf", pdf)
    res2 = r2.json()["results"][0]
    assert res2["status"] == "imported"
    assert res2["asset_id"] != res["asset_id"]
    assert Path(frow["path"]).is_file()
    d2 = client.get(f"/api/papers/{res2['paper_id']}").json()
    frow2 = next(f for f in d2["files"] if f["kind"] == "pdf")
    assert frow2["asset_id"] == res2["asset_id"]
    assert Path(frow2["path"]).is_file() and Path(frow2["path"]) != Path(frow["path"])

    # same NAME different bytes -> folder gets -2 and another new asset
    r3 = _upload(client, "2015_Uploaded_paper_analysis.pdf", b"%PDF-other")
    res3 = r3.json()["results"][0]
    assert res3["status"] == "imported"
    assert res3["folder"] == "2015_Uploaded_paper_analysis-2"
    assert res3["asset_id"] not in {res["asset_id"], res2["asset_id"]}


def test_pdf_inline_disposition(client, papers_root):
    _import(client, papers_root)
    pid = _paper(client, "2023_Test_catalyst")["id"]
    r = client.get(f"/api/papers/{pid}/pdf")
    assert r.status_code == 200
    cd = r.headers.get("content-disposition", "")
    assert "inline" in cd and "attachment" not in cd


def test_requirements_declare_all_imports():
    """Rework-5 #1 regression: every import-time dependency must be pinned
    (a missing one makes FastAPI fail to START on a clean machine)."""
    root = Path(__file__).resolve().parents[1]
    deps = (root / "requirements.txt").read_text(encoding="utf-8").lower()
    for needed in ("fastapi", "uvicorn", "markdown", "python-multipart",
                   "requests", "websocket-client", "httpx"):
        assert needed in deps, f"{needed} missing from requirements.txt"


def test_convert_batch_route_not_swallowed(client, papers_root):
    """Rework-5 #2: POST /api/convert/batch must reach its own endpoint
    (int_parsing on path paper_id = parameterized route swallowed it)."""
    _import(client, papers_root)
    r = client.post("/api/convert/batch", json={"paper_ids": []})
    assert r.status_code == 422  # pydantic body validation
    assert "int_parsing" not in str(r.json())  # route NOT swallowed
    # a valid paper id still reaches the parameterized route
    pid = _paper(client, "2023_Test_catalyst")["id"]
    r2 = client.post(f"/api/convert/{pid}")
    assert r2.status_code in (200, 502)  # md present -> short-circuit 200


def test_groups_kind_filter(client, papers_root):
    """Rework-5 #3: ?kind=smart|manual filters the group list."""
    _import(client, papers_root)
    client.post("/api/groups", json={"name": "m1", "kind": "manual"})
    client.post("/api/groups", json={
        "name": "s1", "kind": "smart", "criteria": {"by": "has_pdf",
                                                    "value": True}})
    smart = client.get("/api/groups?kind=smart").json()
    manual = client.get("/api/groups?kind=manual").json()
    assert smart and all(g["kind"] == "smart" for g in smart)
    assert manual and all(g["kind"] == "manual" for g in manual)
    assert {g["name"] for g in smart} >= {"s1"}
    assert {g["name"] for g in manual} >= {"m1"}
    assert not any(g["name"] == "m1" for g in smart)
    # invalid kind rejected
    assert client.get("/api/groups?kind=bogus").status_code == 422


# ---------------- groups -------------------------------------------------------

def test_groups_manual_crud_and_filter(client, papers_root):
    _import(client, papers_root)
    r = client.post("/api/groups", json={"name": "核心文献", "kind": "manual"})
    gid = r.json()["group_id"]
    ids = [p["id"] for p in client.get("/api/papers").json()][:2]
    r = client.post(f"/api/groups/{gid}/papers",
                    json={"paper_ids": ids, "action": "add"})
    assert r.json()["changed"] == 2
    g = next(g for g in client.get("/api/groups").json() if g["id"] == gid)
    assert g["count"] == 2 and g["kind"] == "manual"
    rows = client.get(f"/api/papers?group_id={gid}").json()
    assert {r["id"] for r in rows} == set(ids)
    # rename + partial unbind + delete-only-unbinds
    assert client.patch(f"/api/groups/{gid}",
                        json={"name": "核心文献2"}).json()["name"] == "核心文献2"
    client.post(f"/api/groups/{gid}/papers",
                json={"paper_ids": ids[:1], "action": "remove"})
    assert next(g for g in client.get("/api/groups").json()
                if g["id"] == gid)["count"] == 1
    client.delete(f"/api/groups/{gid}")
    assert client.get(f"/api/papers").json().__len__() >= 3  # papers intact
    assert client.post("/api/groups",
                       json={"name": "x", "kind": "weird"}).status_code == 422


def test_groups_smart_dynamic(client, papers_root):
    _import(client, papers_root)
    r = client.post("/api/groups", json={
        "name": "2023年文献", "kind": "smart", "criteria": {"by": "year",
                                                            "value": 2023}})
    gid = r.json()["group_id"]
    g = next(g for g in client.get("/api/groups").json() if g["id"] == gid)
    expected = [p["id"] for p in client.get("/api/papers?year=2023").json()]
    assert g["count"] == len(expected) >= 1
    rows = client.get(f"/api/papers?group_id={gid}").json()
    assert {r["id"] for r in rows} == set(expected)
    # has_pdf=false smart group
    r2 = client.post("/api/groups", json={
        "name": "无MD", "kind": "smart", "criteria": {"by": "has_md",
                                                      "value": False}})
    gid2 = r2.json()["group_id"]
    g2 = next(g for g in client.get("/api/groups").json() if g["id"] == gid2)
    manual_nopdf = client.get("/api/papers?has_md=false").json()
    assert g2["count"] == len(manual_nopdf)
    # membership is dynamic: converting flips counts without any binding
    assert client.post("/api/groups", json={
        "name": "bad", "kind": "smart", "criteria": {"by": "nope"}}
    ).status_code == 422
