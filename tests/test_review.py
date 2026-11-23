"""Review/confirm flow tests (phase-1 requirement #3)."""
from __future__ import annotations

from conftest import AIP_MD


def _import(client, papers_root):
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    return r.json()


def _paper_by_folder(client, folder: str) -> int:
    rows = client.get("/api/papers").json()
    return next(r["id"] for r in rows if r["folder"] == folder)


def test_review_queue_lists_low_confidence(client, papers_root):
    _import(client, papers_root)
    q = client.get("/api/review/queue?max_conf=0.75").json()
    # synthetic papers carry filename(0.55/0.5) + markdown(0.65-0.9) sources ->
    # several fields below 0.75 must appear
    assert q["count"] >= 1
    item = q["items"][0]
    assert {"paper_id", "folder", "title", "weak_fields", "missing_fields"} <= set(item)


def test_review_confirm_edit_reject_with_provenance(client, papers_root):
    _import(client, papers_root)
    papers = client.get("/api/papers").json()
    pid = next(p["id"] for p in papers if p["folder"] == "2023_Test_catalyst_low_temperature")
    before = client.get(f"/api/papers/{pid}").json()
    orig_title = before["title"]

    # confirm the current title -> becomes manual 1.0, same value
    r = client.post(f"/api/review/{pid}", json=[
        {"field": "title", "action": "confirm"}])
    assert r.status_code == 200
    prov = {p["field"]: p for p in
            client.get(f"/api/papers/{pid}").json()["provenance"]}
    assert prov["title"]["source"] == "manual" and prov["title"]["confidence"] == 1.0
    assert client.get(f"/api/papers/{pid}").json()["title"] == orig_title

    # edit year
    r = client.post(f"/api/review/{pid}", json=[
        {"field": "year", "action": "edit", "value": "1999"}])
    assert r.status_code == 200
    assert client.get(f"/api/papers/{pid}").json()["year"] == 1999

    # edit authors (semicolon separated)
    r = client.post(f"/api/review/{pid}", json=[
        {"field": "authors", "action": "edit", "value": "Alice B; Carl D"}])
    d = client.get(f"/api/papers/{pid}").json()
    assert d["authors"] == ["Alice B", "Carl D"]
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["authors"]["source"] == "manual"

    # reject doi -> explicit manual clear
    r = client.post(f"/api/review/{pid}", json=[{"field": "doi", "action": "reject"}])
    d = client.get(f"/api/papers/{pid}").json()
    assert d["doi"] is None

    # edit without a value -> 422
    r = client.post(f"/api/review/{pid}", json=[
        {"field": "title", "action": "edit"}])
    assert r.status_code == 422

    # manual decisions never overwritten by a later low-confidence write
    import lithub.main as m
    assert m.db.set_field(pid, "title", "auto override", "crossref", 0.9) is False
    assert client.get(f"/api/papers/{pid}").json()["title"] == orig_title

    # jobs table records the review
    jobs = client.get("/api/jobs").json()
    assert any(j["kind"] == "review" and j["status"] == "done" for j in jobs)


def test_review_queue_missing_fields_flagged(client, papers_root):
    from conftest import make_paper
    # add a paper with almost nothing
    make_paper(papers_root, "2030_Bare_paper", "", with_md=False)
    _import(client, papers_root)
    q = client.get("/api/review/queue?max_conf=0.75&limit=1000").json()
    bare = next(i for i in q["items"] if i["folder"] == "2030_Bare_paper")
    assert "doi" in bare["missing_fields"] and "abstract" in bare["missing_fields"]


def test_per_paper_enrich_records_api_usage(client, papers_root, monkeypatch):
    """逐篇按需补全:Crossref/OpenAlex 被真实调用路径触发且逐次记账;
    hermetic - 网络层用替身,记账断言针对真实代码路径。"""
    import lithub.connectors.crossref as cr
    import lithub.connectors.openalex as oa
    import lithub.main as m

    def fake_query(title, mailto=None, timeout=25):
        return [{"doi": "10.9999/rev.1", "title": title,
                 "authors": ["A Author"], "journal": "J", "year": 2020,
                 "volume": "1", "issue": "2", "pages": "3-4"}]

    monkeypatch.setattr(cr, "query_by_title", fake_query)
    monkeypatch.setattr(oa, "get_by_doi", lambda doi, mailto=None: None)

    _import(client, papers_root)
    pid = _paper_by_folder(client, "2023_Test_catalyst_low_temperature")

    before = m.db.api_usage_stats()
    r = client.post(f"/api/enrich/{pid}")
    assert r.status_code == 200, r.text
    assert r.json()["crossref"]["status"] == "ok"
    after = m.db.api_usage_stats()
    assert after.get("crossref", 0) == before.get("crossref", 0) + 1
    assert after.get("openalex", 0) == before.get("openalex", 0) + 1  # doi now present

    u = client.get("/api/usage").json()
    assert u["usage"]["crossref"] >= 1
    assert u["elsevier"]["weekly_quota"] == 2000
    assert "仅人工触发" in u["elsevier"]["policy"]


def test_thesis_and_conference_journal_values_via_review(client, papers_root):
    """学位论文/会议类文献(Crossref 覆盖弱)可通过审核 UI 人工补全:
    journal 字段接受"硕士学位论文/博士学位论文/会议名"一类值,
    落 manual 留痕、可检索、且不会被自动来源覆盖。"""
    from conftest import make_paper
    make_paper(papers_root, "2018_基于遗传算法的图像分割参数优化方法_张三",
               "", with_md=False)
    _import(client, papers_root)
    pid = _paper_by_folder(client, "2018_基于遗传算法的图像分割参数优化方法_张三")

    r = client.post(f"/api/review/{pid}", json=[
        {"field": "journal", "action": "edit", "value": "硕士学位论文"},
        {"field": "year", "action": "edit", "value": "2018"},
    ])
    assert r.status_code == 200, r.text
    d = client.get(f"/api/papers/{pid}").json()
    assert d["journal"] == "硕士学位论文" and d["year"] == 2018
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["journal"]["source"] == "manual" and prov["journal"]["confidence"] == 1.0

    # 会议类值同样接受
    r = client.post(f"/api/review/{pid}", json=[
        {"field": "journal", "action": "edit", "value": "10th Annual Methods Conference"},
    ])
    assert client.get(f"/api/papers/{pid}").json()["journal"] == \
        "10th Annual Methods Conference"

    # manual 值不被自动补全覆盖(crossref 0.9 < manual 1.0)
    import lithub.main as m
    assert m.db.set_field(pid, "journal", "Some Journal", "crossref", 0.9) is False
    assert client.get(f"/api/papers/{pid}").json()["journal"] == \
        "10th Annual Methods Conference"

    # 学位论文类 journal 值可被 FTS 检索(重建索引后)
    client.post(f"/api/review/{pid}", json=[
        {"field": "journal", "action": "edit", "value": "博士学位论文"}])
    hits = client.get("/api/papers", params={"query": "博士学位论文"}).json()
    assert any(p["id"] == pid for p in hits)
