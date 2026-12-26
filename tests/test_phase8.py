"""Phase-8 tests: title-named landing for every ingest path, batch acquire
progress, CDP batch download with per-domain human-verification gates,
search groups (kind=search), full migration + consistency verify."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest


# ------------------------------------------------------------------ §1 landing

def _make_paper_with_pdf(client, tmp_path, title="A Study of Wake Effects"):
    """Import a single fake pdf via the upload endpoint; returns paper id."""
    files = {"files": ("2023_study_wake.pdf", b"%PDF-1.4 fake-" + b"y" * 64,
                       "application/pdf")}
    r = client.post("/api/import/pdf?enrich=false", files=files)
    assert r.status_code == 200
    entry = r.json()["results"][0]
    assert entry["status"] == "imported"
    return entry["paper_id"]


def test_upload_lands_asset_id_named(client, tmp_path):
    """Uploaded pdfs use content-addressed data/library/{asset_id}.pdf (2.0),
    flat, and the files record points at that path."""
    pid = _make_paper_with_pdf(client, tmp_path)
    lib = tmp_path / "data" / "library"
    pdfs = list(lib.glob("*.pdf"))
    assert len(pdfs) == 1
    row = client.get(f"/api/papers/{pid}").json()
    f = next(x for x in row["files"] if x["kind"] == "pdf")
    assert Path(f["path"]).name == pdfs[0].name
    assert f["asset_id"] and Path(f["path"]).name == f"{f['asset_id']}.pdf"
    assert "A Study of Wake Effects" not in Path(f["path"]).name
    # no folder-tree (v1) structure may be created anymore
    assert not [d for d in lib.iterdir() if d.is_dir()]


def test_title_change_does_not_move_asset_and_replacement_keeps_old(
        client, tmp_path):
    """Title is display metadata only; re-landing different content creates a
    new asset/link and retains the old asset + file untouched."""
    from lithub import managed_v2 as mv2
    import lithub.main as m
    pid = _make_paper_with_pdf(client, tmp_path)
    row0 = client.get(f"/api/papers/{pid}").json()
    before = Path(next(f for f in row0["files"] if f["kind"] == "pdf")["path"])
    before_asset = next(f for f in row0["files"] if f["kind"] == "pdf")["asset_id"]
    old_bytes = before.read_bytes()
    r = client.patch(f"/api/papers/{pid}",
                     json={"title": "Wake Effects Behind Yawed Turbines"})
    assert r.status_code == 200
    row1 = client.get(f"/api/papers/{pid}").json()
    after = Path(next(f for f in row1["files"] if f["kind"] == "pdf")["path"])
    assert after == before and after.is_file() and after.read_bytes() == old_bytes

    # A genuine new content landing uses a new content-addressed file/path and
    # leaves the previous asset file exactly as it was.
    new_src = tmp_path / "new_version.pdf"
    new_src.write_bytes(b"%PDF-1.4 replacement version " + b"z" * 80)
    final = mv2.land_pdf(m.cfg, m.db, pid, new_src)
    assert final.is_file() and final != before
    assert "Yawed" not in final.name
    assert before.is_file() and before.read_bytes() == old_bytes
    d = client.get(f"/api/papers/{pid}").json()
    current = next(f for f in d["files"] if f["kind"] == "pdf")
    assert Path(current["path"]) == final and current["asset_id"] != before_asset
    assert Path(final).read_bytes() == new_src.read_bytes()


def test_long_title_keeps_240_and_writes(client, tmp_path):
    r"""Very long titles keep up to 240 chars of filename (\\?\ long paths
    handle the total length), phase-8 §1.1 'keep the full title'."""
    pid = _make_paper_with_pdf(client, tmp_path)
    long_title = "Extremely detailed experimental investigation " * 8  # 352 chars
    client.patch(f"/api/papers/{pid}", json={"title": long_title})
    from lithub import managed_v2 as mv2
    import lithub.main as m
    stem = mv2.title_stem(m.db, pid)
    assert len(stem) <= 240
    p = mv2._safe_path(mv2.library_root(m.cfg), stem + ".pdf")
    p.write_bytes(b"%PDF-x")
    assert p.is_file()


def test_land_mineru_asset_id_named(client, tmp_path):
    """MinerU artifacts land at data/mineru/{asset_id}.md + {asset_id}_images/,
    never the old title-named data/library/{folder}/full.md tree."""
    import lithub.main as m
    from lithub import managed_v2 as mv2
    pid = _make_paper_with_pdf(client, tmp_path)
    client.patch(f"/api/papers/{pid}", json={"title": "Mineru Landing Check"})
    src = tmp_path / "full.md"
    src.write_text("# Heading\n\n![](images/img0.jpg)\n\ntext", encoding="utf-8")
    imgs = []
    idir = tmp_path / "images"
    idir.mkdir()
    for i in range(2):
        f = idir / f"img{i}.jpg"
        f.write_bytes(b"\xff\xd8jpg" + bytes([i]))
        imgs.append(f)
    landed = mv2.land_mineru_artifacts(m.cfg, m.db, pid, src, imgs)
    md = Path(landed["md_path"])
    asset_id = landed["asset_id"]
    assert asset_id and md.parent == tmp_path / "data" / "mineru"
    assert md.name == f"{asset_id}.md" and "Mineru Landing Check" not in md.name
    assert landed["images"] == 2
    img_dir = tmp_path / "data" / "mineru" / f"{asset_id}_images"
    assert (img_dir / "img0.jpg").is_file() and (img_dir / "img1.jpg").is_file()
    assert landed["image_dir"] == img_dir
    # old title-style tree must not appear
    assert not list((tmp_path / "data" / "library").glob("*full.md"))
    assert not list((tmp_path / "data" / "mineru").glob("Mineru Landing Check*"))
    # asset/components recorded: old images are child assets of the md asset
    comps = m.db._conn.execute(
        "SELECT relative_path, relation FROM asset_components "
        "WHERE parent_asset_id=? ORDER BY ordinal", (asset_id,)).fetchall()
    assert [(c["relative_path"], c["relation"]) for c in comps] == [
        ("images/img0.jpg", "image"), ("images/img1.jpg", "image")]


def test_migrate_all_and_verify(client, papers_root):
    """Full migration over an imported tree: stats reported, title-named
    copies on disk, verify_library reports 0 missing."""
    r = client.post("/api/import", json={"root": str(papers_root),
                                         "enrich": False})
    assert r.status_code == 200
    mig = client.post("/api/library/migrate").json()
    assert mig["total"] >= 3
    assert mig["errors"] == []
    assert mig["pdf_copied"] + mig["pdf_skipped"] >= 2   # 2 papers with pdf
    ver = client.get("/api/library/verify").json()
    assert ver["missing_pdf"] == 0
    assert ver["missing_md"] == 0


def test_search_group_kind(client):
    """§3: search result groups are kind=search."""
    import lithub.main as m
    m._save_search_results("yawed wake", {"entries": [
        {"doi": "10.1000/x", "title": "T"}]})
    row = m.db._conn.execute(
        "SELECT id, kind FROM groups WHERE name LIKE '%yawed wake%'").fetchone()
    assert row and row["kind"] == "search"
    crit = json.loads(m.db.group_row(row["id"])["criteria"] or "{}")
    assert crit.get("query") == "yawed wake"
    # groups API accepts kind=search filter
    r = client.get("/api/groups?kind=search")
    assert any(g["id"] == row["id"] for g in r.json())


# ------------------------------------------------------- §2 batch acquire

def test_convert_batch_51_chunks_like_frontend(client, monkeypatch):
    """fix-批量转MD上限: the backend keeps its 50-id defensive cap; the
    FRONTEND chunks. This test replays the frontend's exact chunking for a
    51-paper selection (chunks of 50 then 1) and asserts neither request
    422s and the combined progress covers all papers. MinerU is stubbed —
    this tests chunking/progress, not conversion."""
    import lithub.main as m
    monkeypatch.setattr(m, "_convert_one",
                        lambda pid: {"status": "converted"})
    ids = []
    for i in range(51):
        pid, _ = m.db.upsert_paper(f"chunk/{i}", import_root="test")
        ids.append(pid)
    # a 51-id body must be rejected (the cap the frontend works around)
    r_all = client.post("/api/convert/batch", json={"paper_ids": ids})
    assert r_all.status_code == 422
    # frontend chunking: <=50 per request
    chunks = [ids[i:i + 50] for i in range(0, len(ids), 50)]
    assert [len(c) for c in chunks] == [50, 1]
    import time
    done_total = 0
    for c in chunks:
        r = client.post("/api/convert/batch", json={"paper_ids": c})
        assert r.status_code == 200, r.text
        bid = r.json()["batch_id"]
        # background-thread worker: poll until done (mock convert is fast)
        p = {"state": "running"}
        for _ in range(100):
            p = client.get(f"/api/batch-progress/{bid}").json()
            if p["state"] == "done":
                break
            time.sleep(0.1)
        assert p["state"] == "done"
        assert len(p.get("results", [])) == len(c)
        done_total += p["done"]
    assert done_total == 51


def test_acquire_batch_progress(client, monkeypatch):
    """Batch acquire runs in background, progress endpoint reports per-item
    status and reaches done."""
    import lithub.main as m

    ids = []
    for i in range(3):
        pid, _ = m.db.upsert_paper(f"acq/{i}", import_root="test")
        m.db.set_field(pid, "doi", f"10.1000/acq{i}", "manual", 1.0)
        ids.append(pid)

    monkeypatch.setattr(m, "_try_acquire",
                        lambda pid, doi, row: {"status": "downloaded",
                                               "via": "open_access"})
    resp = client.post("/api/acquire/batch",
                       json={"paper_ids": ids})
    assert resp.status_code == 200
    bid = resp.json()["batch_id"]
    p = {"state": "running"}
    for _ in range(60):   # wait for the background thread
        p = client.get(f"/api/batch-progress/{bid}").json()
        if p.get("state") == "done":
            break
        time.sleep(0.25)
    assert p["state"] == "done"
    assert p["done"] == 3
    # JSON object keys are strings
    assert all(p["items"][str(i)] == "downloaded" for i in ids)


# ------------------------------------------------- §4 CDP batch + gates

class _FakeCdp:
    """Fake downloader: calls the domain gate once, drops a fake pdf."""
    calls = []

    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def download_via_doi(self, doi, out_dir, domain_gate=None, **k):
        _FakeCdp.calls.append(doi)
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "dl.pdf"
        f.write_bytes(b"%PDF-1.4 cdp-fake")
        host = "www.fake-publisher.com"
        if domain_gate and not domain_gate(host):
            return {"status": "cancelled", "reason": "gate rejected"}
        return {"status": "downloaded", "pdf_path": str(f)}


def test_cdp_batch_gates_and_downloads(client, monkeypatch):
    import lithub.main as m
    monkeypatch.setattr("lithub.connectors.cdp.CdpDownloader", _FakeCdp)

    # eligible: article without pdf; rejected: other-kind (PPT-like), has-pdf
    p_ok, _ = m.db.upsert_paper("cdp/ok", import_root="test")
    m.db.set_field(p_ok, "kind", "article", "manual", 1.0)
    m.db.set_field(p_ok, "doi", "10.1000/cdp-ok", "manual", 1.0)
    p_ppt, _ = m.db.upsert_paper("cdp/ppt", import_root="test")
    m.db.set_field(p_ppt, "kind", "other", "manual", 1.0)
    m.db.set_field(p_ppt, "doi", "10.1000/cdp-ppt", "manual", 1.0)
    p_has, _ = m.db.upsert_paper("cdp/has", import_root="test")
    m.db.set_field(p_has, "kind", "article", "manual", 1.0)
    m.db.set_field(p_has, "doi", "10.1000/cdp-has", "manual", 1.0)
    m.db.upsert_file(p_has, "pdf", Path("x.pdf"), "paper.pdf", "sha-x", 10, "")
    m.db.set_status(p_has, pdf_status="available")

    r = client.post("/api/cdp/batch",
                    json={"paper_ids": [p_ok, p_ppt, p_has, 9999]})
    assert r.status_code == 200
    body = r.json()
    assert body["eligible"] == [p_ok]
    reasons = {x["paper_id"]: x["reason"] for x in body["rejected"]}
    assert "kind=" in reasons[p_ppt]
    assert "already" in reasons[p_has]
    assert reasons[9999] == "not_found"

    bid = body["batch_id"]
    # the worker pauses at the domain gate -> confirm it from the "frontend"
    confirmed = False
    final = None
    for _ in range(120):
        p = client.get(f"/api/cdp/batch/{bid}/progress").json()
        if p["pending_domain"] and not confirmed:
            assert p["items"][str(p_ok)] == "human_verify"
            cr = client.post(f"/api/cdp/batch/{bid}/confirm-domain",
                             json={"domain": p["pending_domain"], "ok": True})
            assert cr.status_code == 200
            confirmed = True
        if p["state"] in ("done", "error"):
            final = p
            break
        time.sleep(0.25)
    assert final and final["state"] == "done"
    assert final["items"][str(p_ok)] == "downloaded"
    assert confirmed, "gate must pause for human confirmation"
    # pdf landed title-named and the paper is available
    frow = m.db.get_file(p_ok, "pdf")
    assert frow and frow["path"].endswith(".pdf")
    assert m.db.paper_row(p_ok)["pdf_status"] == "available"


def test_cdp_batch_gate_reject_skips_this_paper_only(client, monkeypatch):
    """ok=false at the gate skips THIS PAPER.

    phase-9 semantics: one supplier serves both accessible and paid articles,
    so a skip must never widen to the whole publisher on its own. The paper is
    filed as skipped_by_user, lands in the user's "no access / paid" group and
    gets a job row - a skip is never silent."""
    import lithub.main as m
    monkeypatch.setattr("lithub.connectors.cdp.CdpDownloader", _FakeCdp)
    pid, _ = m.db.upsert_paper("cdp/skip", import_root="test")
    m.db.set_field(pid, "kind", "article", "manual", 1.0)
    m.db.set_field(pid, "doi", "10.1000/cdp-skip", "manual", 1.0)
    r = client.post("/api/cdp/batch", json={"paper_ids": [pid]})
    bid = r.json()["batch_id"]
    final = None
    for _ in range(120):
        p = client.get(f"/api/cdp/batch/{bid}/progress").json()
        pend = p.get("pending") or {}
        if p["pending_domain"] and not pend.get("decision"):
            client.post(f"/api/cdp/batch/{bid}/confirm-domain",
                        json={"domain": p["pending_domain"], "ok": False})
        if p["state"] in ("done", "error"):
            final = p
            break
        time.sleep(0.25)
    assert final["state"] == "done"
    assert final["items"][str(pid)] == "skipped_by_user"
    assert m.db.get_file(pid, "pdf") is None
    # filed where the user can find it again, with a reason on record
    gid = m.db.group_id_by_name("不可获取-无权限/需付费")
    assert gid and pid in m.db.group_paper_ids(gid)
    jobs = [j for j in m.db.list_jobs(20)
            if j["paper_id"] == pid and j["status"] == "skipped_by_user"]
    assert jobs and "人工跳过" in jobs[0]["detail"]
    # nothing was remembered about the publisher: a skip is per paper
    assert m.db.paper_skip(pid) is None
