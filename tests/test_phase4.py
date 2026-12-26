"""Phase-4 tests: semi-auto dedup, batch confirm, batch DOI, merge undo,
first-run bootstrap."""
from __future__ import annotations

import sys
from pathlib import Path

from conftest import AIP_MD, make_paper, open_test_db

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _paper(client, folder_hint):
    return next(p for p in client.get("/api/papers").json()
                if folder_hint in p["folder"])


# ---------------- keep suggestion criteria -----------------------------------

def test_keep_suggestion_criteria():
    from lithub.db import Database
    import tempfile
    db = open_test_db(Path(tempfile.mkdtemp()) / "t.db")
    complete = {"folder": "x/a", "pdf_status": "available",
                "md_status": "available", "year": 2020}
    partial_new = {"folder": "x/b", "pdf_status": "available",
                   "md_status": "missing", "year": 2024}
    # completeness beats newer year
    s = db.keep_suggestion(complete, partial_new)
    assert s["keep"] == "a" and "PDF+MD 齐全" in s["reasons"]
    # both complete -> newer year wins
    s2 = db.keep_suggestion(complete, {**complete, "year": 2023, "folder": "x/c"})
    assert s2["keep"] == "b" and "年份更新" in s2["reasons"]
    # pilot copy loses on tie
    pilot = {"folder": "P001", "pdf_status": "available",
             "md_status": "available", "year": 2020}
    tree = {"folder": "入学后/文献/2020_X", "pdf_status": "available",
            "md_status": "available", "year": 2020}
    s3 = db.keep_suggestion(pilot, tree)
    assert s3["keep"] == "b" and "非试运行副本" in s3["reasons"]
    db.close()


# ---------------- auto-merge + undo full loop ---------------------------------

def _seed_same_doi_pair(client, papers_root):
    from conftest import make_paper as mp
    mp(papers_root, "2022_Paper_one", AIP_MD)                       # pdf+md
    mp(papers_root, "2022_Paper_two", "", with_md=False)            # pdf only
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    a = _paper(client, "Paper_one")
    b = _paper(client, "Paper_two")
    # same doi, and give the dropper a tag + a field the keeper lacks
    for pid in (a["id"], b["id"]):
        client.patch(f"/api/papers/{pid}", json={"doi": "10.9999/dup.1"})
    client.post(f"/api/papers/{b['id']}/tags", json={"name": "droptag"})
    # dropper carries a journal the keeper lacks; keeper's journal is empty
    client.post(f"/api/review/{b['id']}", json=[
        {"field": "journal", "action": "edit", "value": "Physics of Fluids"}])
    client.patch(f"/api/papers/{a['id']}", json={"journal": ""})  # manual clear
    return a, b


def test_auto_merge_follows_suggestion_and_undo_restores(client, papers_root):
    a, b = _seed_same_doi_pair(client, papers_root)
    q = client.get("/api/duplicates/papers?min_score=0.65").json()
    pair = next(p for p in q["items"] if p["same_doi"])
    assert pair["suggestion"]["keep"] == "a"  # complete pdf+md wins

    r = client.post("/api/duplicates/auto-merge")
    assert r.status_code == 200
    body = r.json()
    assert body["merged"] == 1 and body["results"][0]["kept"].endswith("Paper_one")
    ml = body["results"][0]["merge_log_id"]

    # merged state: the pair collapsed; dropper's tag unioned. The keeper's
    # journal was MANUALLY cleared earlier, so merge (0.5) correctly refuses
    # to refill it - provenance rule by design (fill-from-dropper path is
    # covered by test_merge_papers_full_flow).
    rows = client.get("/api/papers").json()
    folders = [r["folder"] for r in rows]
    assert "2022_Paper_two" not in folders and "2022_Paper_one" in folders
    d = client.get(f"/api/papers/{a['id']}").json()
    assert "droptag" in d["tags"]
    assert d["journal"] is None  # manual clear protected from merge refill

    # ---- undo restores the dropped paper completely -----------------------
    r = client.post(f"/api/merge/undo/{ml}")
    assert r.status_code == 200, r.text
    u = r.json()
    restored = client.get(f"/api/papers/{u['restored_paper_id']}").json()
    assert restored["folder"].endswith("Paper_two")
    assert restored["doi_normalized"] == "10.9999/dup.1"
    assert restored["journal"] == "Physics of Fluids"
    assert "droptag" in restored["tags"]
    assert restored["pdf_status"] == "available"
    assert restored["md_status"] == "missing"
    files = [f for f in restored["files"] if f["kind"] == "pdf"]
    assert len(files) == 1
    # keeper reverted: moved files gone, tag removed, journal cleared again
    keep = client.get(f"/api/papers/{a['id']}").json()
    assert "droptag" not in keep["tags"]
    assert keep["journal"] is None
    keep_pdfs = [f for f in keep["files"] if f["kind"] == "pdf"]
    assert len(keep_pdfs) == 1  # its own pdf only

    # second undo -> 409
    assert client.post(f"/api/merge/undo/{ml}").status_code == 409
    assert client.post("/api/merge/undo/999999").status_code == 404

    # merge list marks undone
    merges = client.get("/api/merges").json()
    assert merges[0]["undone"] is True or merges[0]["undone"] == 1


# ---------------- same-sha auto-mark + rollback -------------------------------

def test_auto_mark_and_rollback(client, papers_root):
    import hashlib
    from conftest import make_paper as mp
    r1 = papers_root / "rootA"
    r2 = papers_root / "rootB"
    r1.mkdir(); r2.mkdir()
    mp(r1, "2020_Paper_one", AIP_MD)
    p2dir = mp(r2, "2020_Paper_two", "", with_md=False, with_pdf=True)
    src = r1 / "2020_Paper_one" / "paper.pdf"
    (p2dir / "paper.pdf").write_bytes(src.read_bytes())  # byte-identical copy
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})

    r = client.post("/api/duplicates/files/auto-mark")
    assert r.status_code == 200
    marked = r.json()["files_marked"]
    assert marked >= 1
    pid = _paper(client, "Paper_one")["id"]
    d = client.get(f"/api/papers/{pid}").json()
    dup = [f for f in d["files"] if f["status"] == "duplicate"]
    assert dup  # pure bookkeeping visible

    r = client.post("/api/duplicates/files/rollback")
    assert r.json()["files_restored"] >= marked
    d = client.get(f"/api/papers/{pid}").json()
    assert not [f for f in d["files"] if f["status"] == "duplicate"]
    # disk untouched by design - files still all present
    assert src.is_file() and (p2dir / "paper.pdf").is_file()


# ---------------- version conflicts -------------------------------------------

def test_version_conflicts_lists_different_pdfs(client, papers_root):
    d = papers_root / "2025_Versioned_paper"
    make_paper(d.parent, "2025_Versioned_paper", AIP_MD)
    (d / "other_copy.pdf").write_bytes(b"%PDF-different-version")  # diff bytes
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    r = client.get("/api/duplicates/versions")
    assert r.status_code == 200
    item = next(v for v in r.json()["items"]
                if v["folder"] == "2025_Versioned_paper")
    stars = [v for v in item["versions"] if v["suggested_primary"]]
    assert len(stars) == 1 and stars[0]["rel_path"] == "paper.pdf"
    assert len(item["versions"]) == 2


# ---------------- review batch modes ------------------------------------------

def test_review_batch_papers_and_source(client, papers_root):
    _seed_same_doi_pair(client, papers_root)  # gives low-conf fields
    ids = [p["id"] for p in client.get("/api/papers").json()]
    r = client.post("/api/review/batch",
                    json={"mode": "papers", "paper_ids": ids[:1]})
    assert r.status_code == 200
    body = r.json()
    assert body["fields_confirmed"] >= 1
    d = client.get(f"/api/papers/{ids[0]}").json()
    prov = {p["field"]: p for p in d["provenance"]}
    lows = [f for f in ("title", "year", "journal", "doi", "authors", "abstract")
            if f in prov and prov[f]["confidence"] < 0.75]
    assert not lows  # everything below threshold is now manual
    # source mode confirms every filename-sourced field everywhere
    r2 = client.post("/api/review/batch",
                     json={"mode": "source", "sources": ["filename"]})
    assert r2.status_code == 200 and r2.json()["fields_confirmed"] >= 0
    # invalid bodies
    assert client.post("/api/review/batch",
                       json={"mode": "papers", "paper_ids": []}).status_code == 422
    assert client.post("/api/review/batch",
                       json={"mode": "source", "sources": []}).status_code == 422


# ---------------- batch DOI enrichment (rate-limited, booked) -----------------

def test_enrich_batch_skips_cjk_and_books_usage(client, papers_root, monkeypatch):
    import lithub.connectors.crossref as cr
    import lithub.connectors.openalex as oa
    import lithub.main as m
    import lithub.importer as imp

    calls = {"n": 0}

    def fake_query(title, mailto=None, timeout=25):
        calls["n"] += 1
        return [{"doi": f"10.9999/batch.{calls['n']}", "title": title,
                 "authors": ["A Author"], "journal": "J", "year": 2020}]

    monkeypatch.setattr(cr, "query_by_title", fake_query)
    monkeypatch.setattr(oa, "get_by_doi",
                        lambda doi, mailto=None: {"doi": doi, "title": "x",
                                                  "authors": [], "year": 2020})
    sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

    # one english-titled paper without doi + one chinese-titled (must skip)
    mp = papers_root / "2030_Batch_target"
    make_paper(papers_root, "2030_Batch_target", "", with_md=False)
    make_paper(papers_root, "2030_中文标题文献", "", with_md=False)
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    before = m.db.api_usage_stats()

    r = client.post("/api/enrich/batch", json={"limit": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    # fixture papers without doi also qualify - every attempt is booked
    assert body["attempted"] == len(body["results"]) >= 1
    assert body["new_dois"] == body["attempted"]        # stub always matches
    folders_hit = [x["folder"] for x in body["results"]]
    assert any("Batch_target" in f for f in folders_hit)
    assert not any("中文" in f for f in folders_hit)    # CJK skipped honestly
    target = _paper(client, "Batch_target")
    assert target["doi_normalized"].startswith("10.9999/batch.")
    zh = _paper(client, "中文标题文献")
    assert zh["doi_normalized"] is None
    # rate limiting engaged and booked in api_usage (crossref+openalex per try)
    assert sleeps and all(s >= 6 for s in sleeps)
    after = m.db.api_usage_stats()
    assert after.get("crossref", 0) == before.get("crossref", 0) + body["attempted"]
    assert after.get("openalex", 0) >= before.get("openalex", 0) + 1


# ---------------- first-run bootstrap -----------------------------------------

def test_first_run_bootstrap(tmp_path, monkeypatch):
    """scripts/first_run.py creates the database and imports the configured
    library.default_root once, then is a no-op.

    It runs against a stand-in deployment folder. It used to overwrite the
    user's REAL config/config.local.json (restoring it in `finally`) and to put
    a scratch database into the real data/ - a hard kill in between would have
    left the config lost (noticed 2026-12-07: the file's mtime changed on every
    full test run)."""
    from lithub import config as config_mod
    from lithub.config import Config
    from lithub.db import Database
    sys.path.insert(0, str(ROOT / "scripts"))
    import first_run  # noqa: E402

    tree = tmp_path / "lit"
    make_paper(tree, "2020_Boot_paper", AIP_MD)
    # a stand-in for the deployment folder: config/ and data/ live under it
    deploy = tmp_path / "deploy"
    dbfile = deploy / "data" / "first-run-test.db"
    (deploy / "config").mkdir(parents=True)
    (deploy / "config" / "config.local.json").write_text(json_dumps(
        {"database": {"path": str(dbfile)},
         "library": {"default_root": str(tree)}}), encoding="utf-8")
    monkeypatch.setattr(config_mod, "PACKAGE_ROOT", deploy)   # default_root() follows
    real_local = ROOT / "config" / "config.local.json"
    before = real_local.read_bytes() if real_local.is_file() else None

    rc = first_run.main()
    assert rc == 0
    cfg = Config.load()
    assert cfg.root == deploy.resolve()
    db = open_test_db(cfg.db_path())
    assert db.stats()["papers"] == 1
    db.close()
    # second call is a no-op (papers present)
    assert first_run.main() == 0
    # nothing of the real deployment was touched
    assert (real_local.read_bytes() if real_local.is_file() else None) == before
    assert not (ROOT / "data" / "first-run-test.db").exists()


def json_dumps(obj):
    import json
    return json.dumps(obj, ensure_ascii=False)
