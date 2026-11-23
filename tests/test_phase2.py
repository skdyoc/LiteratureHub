"""Phase-2 tests: suspected pairs, paper merge, file duplicate marking."""
from __future__ import annotations

from conftest import AIP_MD, INLINE_MD, make_paper


def _two_similar_papers(tmp_path):
    """Keeper has NO md (filename-only metadata, empty journal/authors);
    dropper has the full AIP md. Merge should fill the empty fields."""
    r1 = tmp_path / "rootA"
    r2 = tmp_path / "rootB"
    r1.mkdir(); r2.mkdir()
    make_paper(r1, "2023_Catalyst_study", "", with_md=False)
    make_paper(r2, "2023_Catalyst_studies", AIP_MD, with_pdf=False)
    (r2 / "2023_Catalyst_studies" / "extra_note.txt").write_text("x", encoding="utf-8")
    return r1, r2


def test_suspected_pairs_endpoint(client, papers_root):
    from conftest import make_paper
    # two entries with nearly identical titles
    make_paper(papers_root, "2020_Heat_transfer_in_catalyst", INLINE_MD)
    make_paper(papers_root, "2020_Heat_transfer_in_catalysts", "", with_md=False)
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    q = client.get("/api/duplicates/papers?min_score=0.65").json()
    assert q["count"] >= 1
    top = q["items"][0]
    assert {"score", "a", "b"} <= set(top)


def test_merge_papers_full_flow(client, tmp_path):
    r1, r2 = _two_similar_papers(tmp_path)
    client.post("/api/import", json={"root": str(r1), "enrich": False})
    client.post("/api/import", json={"root": str(r2), "enrich": False})
    rows = client.get("/api/papers").json()
    assert len(rows) == 2
    a = next(p for p in rows if p["folder"] == "2023_Catalyst_study")
    b = next(p for p in rows if p["folder"] == "2023_Catalyst_studies")
    assert a["journal"] is None and a["authors"] == []

    # give the dropper a tag so we can check tag union
    client.post(f"/api/papers/{b['id']}/tags", json={"name": "待核对"})

    r = client.post(f"/api/merge/{a['id']}/{b['id']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kept"] == "2023_Catalyst_study"
    assert body["files_moved"] >= 1        # md/images/layout/extra assets
    assert "journal" in body["fields_filled"]   # filled from dropper
    assert "authors" in body["fields_filled"]
    # identical boilerplate assets (same fake jpg/json bytes) skipped by sha
    assert body["files_skipped_same_sha"] >= 1

    rows = client.get("/api/papers").json()
    assert len(rows) == 1 and rows[0]["id"] == a["id"]
    d = client.get(f"/api/papers/{a['id']}").json()
    assert "待核对" in d["tags"]
    assert d["journal"] == "Physics of Fluids"
    assert d["authors"][0] == "Alex Rivera"
    kinds = sorted({f["kind"] for f in d["files"]})
    assert "md" in kinds and "other" in kinds  # md + extra_note.txt landed
    assert d["md_status"] == "available"       # merged md flips the status? see below

    # jobs table records the merge decision
    jobs = client.get("/api/jobs").json()
    assert any(j["kind"] == "merge" and j["status"] == "done" for j in jobs)

    # merging a paper into itself is rejected
    assert client.post(f"/api/merge/{a['id']}/{a['id']}").status_code == 422
    assert client.post(f"/api/merge/{a['id']}/99999").status_code == 404


def test_merge_same_sha_files_skipped(client, papers_root, monkeypatch):
    """Identical files (same sha) are not duplicated on merge."""
    import hashlib
    from conftest import make_paper
    r1 = papers_root / "rootA"
    r2 = papers_root / "rootB"
    r1.mkdir(); r2.mkdir()
    make_paper(r1, "2020_Paper_one", AIP_MD)
    p2 = make_paper(r2, "2020_Paper_two", "", with_md=False, with_pdf=True)
    # make the two pdfs byte-identical
    src = r1 / "2020_Paper_one" / "paper.pdf"
    (p2 / "paper.pdf").write_bytes(src.read_bytes())
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    rows = client.get("/api/papers").json()
    a = next(p for p in rows if p["folder"].endswith("Paper_one"))
    b = next(p for p in rows if p["folder"].endswith("Paper_two"))
    n_before = len(client.get(f"/api/papers/{a['id']}").json()["files"])
    r = client.post(f"/api/merge/{a['id']}/{b['id']}")
    body = r.json()
    assert body["files_skipped_same_sha"] >= 1  # the identical pdf
    d = client.get(f"/api/papers/{a['id']}").json()
    pdfs = [f for f in d["files"] if f["kind"] == "pdf"]
    assert len(pdfs) == 1  # not duplicated


def test_file_status_marking(client, papers_root):
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    pid = client.get("/api/papers").json()[0]["id"]
    f = client.get(f"/api/papers/{pid}").json()["files"][0]
    r = client.post(f"/api/files/{f['id']}/status", json={"status": "duplicate"})
    assert r.status_code == 200
    d = client.get(f"/api/papers/{pid}").json()
    assert next(x for x in d["files"] if x["id"] == f["id"])["status"] == "duplicate"
    # restore
    client.post(f"/api/files/{f['id']}/status", json={"status": "indexed"})
    d = client.get(f"/api/papers/{pid}").json()
    assert next(x for x in d["files"] if x["id"] == f["id"])["status"] == "indexed"
    # invalid status rejected; disk file untouched either way
    assert client.post(f"/api/files/{f['id']}/status",
                       json={"status": "bogus"}).status_code == 422
    assert client.post("/api/files/999999/status",
                       json={"status": "duplicate"}).status_code == 404
