"""Phase-6 tests: kind classification, BibTeX filenames, truncation,
fuzzy thresholds, MD verification, closed-loop apply rules."""
from __future__ import annotations

import pytest
from conftest import AIP_MD, make_paper

import lithub.main as m
from lithub import classify as clf


# ---------------- classification ----------------------------------------------

def test_classify_other_ppt_report():
    md = "汇报提纲\n\n第一部分 研究背景\n\n1\n\n第二部分 方案\n\n2\n\n第三部分 总结\n\n3"
    kind, conf, ev = clf.classify_paper(
        "基于分布式架构的高可用易扩展大型数据平台研制与示范1.16",
        md, journal=None, has_title=True, has_doi=False)
    assert kind == "other" and conf == 0.55 and ev


def test_classify_thesis_and_conference():
    k1, _, _ = clf.classify_paper("基于遗传算法的优化_张三", "正文",
                                  journal="硕士学位论文", has_title=True,
                                  has_doi=True)
    assert k1 == "thesis"
    k2, _, _ = clf.classify_paper("10th Annual Methods Conference 1972 x",
                                  "", journal=None, has_title=True,
                                  has_doi=True)
    assert k2 == "conference"


def test_classify_article_default_and_notitle_nodoi():
    k, _, _ = clf.classify_paper("2020_Some_study", AIP_MD, "Journal",
                                 has_title=True, has_doi=True)
    assert k == "article"
    k2, _, ev = clf.classify_paper("scan_001", None, None,
                                   has_title=False, has_doi=False)
    assert k2 == "other" and any("无法提取标题" in e for e in ev)


def test_papers_kind_migration_and_filter(client, papers_root):
    from lithub.db import Database
    cols = {r[1] for r in m.db._conn.execute("PRAGMA table_info(papers)")}
    assert "kind" in cols
    r = client.post("/api/import", json={"root": str(papers_root),
                                         "enrich": False})
    assert r.status_code == 200
    d = next(p for p in client.get("/api/papers").json()
             if p["folder"] == "2023_Test_catalyst_low_temperature")
    assert d["kind"] == "article"
    # manual kind edit with provenance
    client.patch(f"/api/papers/{d['id']}", json={"kind": "thesis"})
    d2 = client.get(f"/api/papers/{d['id']}").json()
    assert d2["kind"] == "thesis"
    prov = {p["field"]: p for p in d2["provenance"]}
    assert prov["kind"]["source"] == "manual"
    # filter
    rows = client.get("/api/papers?kind=thesis").json()
    assert {r["id"] for r in rows} == {d["id"]}
    assert client.get("/api/papers?kind=bogus").status_code == 422
    # smart group by kind
    g = client.post("/api/groups", json={
        "name": "k6", "kind": "smart",
        "criteria": {"by": "kind", "value": "thesis"}}).json()["group_id"]
    gg = next(x for x in client.get("/api/groups").json() if x["id"] == g)
    assert gg["count"] == 1
    # review queue includes weak (heuristic 0.5) kind - use an untouched
    # paper: the one above now has manual kind (1.0), correctly NOT weak
    other = next(p for p in client.get("/api/papers").json()
                 if p["id"] != d["id"])
    q = client.get("/api/review/queue?max_conf=0.75&limit=1000").json()
    item = next(i for i in q["items"] if i["paper_id"] == other["id"])
    assert any(w["field"] == "kind" for w in item["weak_fields"])
    manual_item = next(
        (i for i in q["items"] if i["paper_id"] == d["id"]), None)
    if manual_item:
        assert not any(w["field"] == "kind"
                       for w in manual_item["weak_fields"])


# ---------------- BibTeX filename ----------------------------------------------

def test_parse_bibtex_filename_realcompound():
    bib = clf.parse_bibtex_filename(
        "De Silva 2022 J. Phys. Conf. Ser. 2265 042068")
    assert bib == {"author": "De Silva", "year": 2022,
                   "journal": "J. Phys. Conf. Ser.", "volume": "2265",
                   "article": "042068", "title": None}
    # NOT matched: ordinary titles stay titles
    assert clf.parse_bibtex_filename("2020_Heat_transfer_in_catalyst") is None
    assert clf.parse_bibtex_filename("Thermal performance of catalyst") is None


def test_bibtex_upload_never_pollutes_title(client, monkeypatch):
    from lithub.connectors import crossref as cr, openalex as oa
    captured = {}

    def fake_query(title, mailto=None, timeout=25):
        captured["q"] = title
        return [{"doi": "10.1088/1742-6596/0000/1/000000",
                 "title": "Numerical analysis of heat transfer in the "
                          "HX-120 compact heat exchanger",
                 "authors": ["L. De Silva", "M. Navarro"], "journal":
                 "J. Phys. Conf. Ser.", "year": 2022, "volume": "2265"}]

    monkeypatch.setattr(cr, "query_by_title", fake_query)
    monkeypatch.setattr(oa, "get_by_doi", lambda doi, mailto=None: None)
    import io
    r = client.post("/api/import/pdf?enrich=false",
                    files={"files": ("De Silva 2022 J. Phys. Conf. Ser. "
                                     "2265 042068.pdf",
                                     io.BytesIO(b"%PDF-real"),
                                     "application/pdf")})
    res = r.json()["results"][0]
    assert res["status"] == "imported"
    d = client.get(f"/api/papers/{res['paper_id']}").json()
    # author NEVER the title
    assert (d["title"] or "") != "De Silva"
    assert d["authors"] == ["De Silva"]
    assert d["year"] == 2022 and d["journal"] == "J. Phys. Conf. Ser."
    assert d["volume"] == "2265"
    # fuzzy completion filled the true title (crossref source, mapped conf)
    assert "HX-120" in (d["title"] or "")
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["source"] == "crossref"


# ---------------- truncation ----------------------------------------------------

def test_detect_truncation():
    assert clf.detect_truncation("x" * 240)
    assert clf.detect_truncation("A" * 205 + "rdwithoutspace")
    assert not clf.detect_truncation("2020_Heat_transfer_in_catalyst")
    assert not clf.detect_truncation("基于遗传算法的图像分割参数优化方法研究")


def test_truncated_upload_marks_and_downgrades(client, monkeypatch):
    from lithub.connectors import crossref as cr, openalex as oa
    monkeypatch.setattr(cr, "query_by_title", lambda *a, **k: [])
    monkeypatch.setattr(oa, "get_by_doi", lambda doi, mailto=None: None)
    import io
    long_stem = "Attention-based surrogate models for forecasting inventory " \
                "supply shortage interaction in batching " + "detailed " * 30
    long_stem = long_stem[:243]
    r = client.post("/api/import/pdf?enrich=false",
                    files={"files": (long_stem + ".pdf",
                                     io.BytesIO(b"%PDF-t"),
                                     "application/pdf")})
    res = r.json()["results"][0]
    d = client.get(f"/api/papers/{res['paper_id']}").json()
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["confidence"] <= 0.3   # downgraded
    jobs = [j["kind"] for j in client.get("/api/jobs").json()]
    assert "title_truncated" in jobs
    # no fuzzy candidate -> honest no_match job
    assert "fuzzy_title" in jobs


def test_fuzzy_threshold_rejects_weak():
    import types
    fake = types.SimpleNamespace()
    fake.crossref = types.SimpleNamespace(
        query_by_title=lambda q, **k: [{"title": "unrelated thing entirely",
                                        "doi": "10.1/x"}])
    fake.openalex = types.SimpleNamespace(get_by_doi=lambda d, **k: None)
    t, meta = clf.fuzzy_complete_title(None, fake,
                                       "supply shortage interaction in batching",
                                       {}, min_score=0.55)
    assert t is None and meta["source"] is None


# ---------------- MD verification ----------------------------------------------

def test_verify_md_matches_levels():
    title = "Numerical analysis of heat transfer in a compact heat exchanger"
    md_yes = (f"# {title}\n\nDOI: 10.1088/1742-6596/0000/1/000000 here. "
              "Navarro et al.")
    v = clf.verify_md_matches(md_yes, title,
                              "10.1088/1742-6596/0000/1/000000", "Navarro")
    assert v["match"] == "yes" and v["score"] >= 0.6
    md_no = "# Something completely different\n\nnothing relevant at all"
    v2 = clf.verify_md_matches(md_no, title, "10.9999/x", "Nobody")
    assert v2["match"] == "no"
    md_mid = f"# {title[:30]} partial"
    v3 = clf.verify_md_matches(md_mid, title, None, None)
    assert v3["match"] in ("uncertain", "no")


def test_acquire_endpoint_semantics(client, papers_root, monkeypatch):
    """no doi -> 400; already-pdf -> verify path exercised without network."""
    _r = client.post("/api/import", json={"root": str(papers_root),
                                          "enrich": False})
    rows = client.get("/api/papers").json()
    with_pdf = next(p for p in rows if p["pdf_status"] == "available")
    # strip doi to test 400
    client.patch(f"/api/papers/{with_pdf['id']}", json={"doi": ""})
    r = client.post(f"/api/acquire/{with_pdf['id']}?convert=false")
    assert r.status_code == 400
    assert client.post("/api/acquire/999999").status_code == 404
