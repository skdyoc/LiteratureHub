"""API integration tests via TestClient (no network: enrich disabled / 501 paths)."""
from __future__ import annotations


def _import(client, papers_root, enrich=False):
    r = client.post("/api/import",
                    json={"root": str(papers_root), "enrich": enrich})
    assert r.status_code == 200, r.text
    return r.json()


def test_index_and_stats(client, papers_root):
    r = client.get("/")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    assert b"<html" not in r.content.lower()
    data = _import(client, papers_root)
    assert len(data["papers"]) == 3
    s = client.get("/api/stats").json()
    assert s["papers"] == 3 and s["with_pdf"] == 3 and s["with_md"] == 2


def test_list_filter_and_fts_search(client, papers_root):
    _import(client, papers_root)
    rows = client.get("/api/papers?query=catalyst").json()
    assert len(rows) >= 1
    rows = client.get("/api/papers?query=zzznothing").json()
    assert rows == []
    rows = client.get("/api/papers?has_pdf=false").json()
    assert rows == []
    rows = client.get("/api/papers?sort=year_desc").json()
    assert rows[0]["year"] >= rows[1]["year"]


def _paper_by_folder(client, folder: str) -> int:
    rows = client.get("/api/papers").json()
    return next(r["id"] for r in rows if r["folder"] == folder)


def test_detail_contains_files_and_provenance(client, papers_root):
    _import(client, papers_root)
    pid = _paper_by_folder(client, "2023_Test_catalyst_low_temperature")
    d = client.get(f"/api/papers/{pid}").json()
    kinds = {f["kind"] for f in d["files"]}
    assert {"pdf", "md", "image", "layout", "source_name"} <= kinds
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["source"] in ("markdown", "filename")


def test_edit_paper_sets_manual_provenance(client, papers_root):
    _import(client, papers_root)
    pid = client.get("/api/papers").json()[0]["id"]
    r = client.patch(f"/api/papers/{pid}",
                     json={"title": "Manually fixed title", "year": "1999",
                           "keywords": "a, b"})
    assert r.status_code == 200
    d = client.get(f"/api/papers/{pid}").json()
    assert d["title"] == "Manually fixed title"
    assert d["year"] == 1999
    assert d["keywords"] == ["a", "b"]
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["title"]["source"] == "manual" and prov["title"]["confidence"] == 1.0


def test_markdown_endpoint_sanitizes(client, papers_root):
    _import(client, papers_root)
    pid = _paper_by_folder(client, "2023_Test_catalyst_low_temperature")  # has images
    r = client.get(f"/api/papers/{pid}/markdown")
    assert r.status_code == 200
    html = r.json()["html"]
    assert "<script" not in html
    assert f'src="/api/papers/{pid}/images/' in html  # image rewritten to guarded route


def test_pdf_and_image_guard(client, papers_root):
    _import(client, papers_root)
    pid = _paper_by_folder(client, "2023_Test_catalyst_low_temperature")  # has images
    r = client.get(f"/api/papers/{pid}/pdf")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.content.startswith(b"%PDF")
    ok = client.get(f"/api/papers/{pid}/images/aaa111.jpg")
    assert ok.status_code == 200
    # NB: a bare ".." segment is normalized away by the HTTP client/routing and
    # never reaches the file endpoint, so only in-path/encoded cases are tested.
    for bad in ["..%2Fevil", "sub/evil.jpg", "..\\evil.jpg", ""]:
        resp = client.get(f"/api/papers/{pid}/images/{bad}")
        assert resp.status_code in (400, 404), (bad, resp.status_code)
    assert client.get(f"/api/papers/{pid}/images/nope.jpg").status_code == 404


def test_convert_mineru_not_configured_is_honest(client, papers_root, monkeypatch):
    # hermetic: a real token may exist in workspace secrets/ on this machine -
    # tests must never reach the network, so simulate "token file absent"
    import lithub.connectors.mineru as mineru_mod
    from lithub.connectors.base import NotConfigured

    def _no_token(path):
        raise NotConfigured("mineru", "(test) token file absent")

    monkeypatch.setattr(mineru_mod, "_token_from_file", _no_token)
    _import(client, papers_root)
    papers = client.get("/api/papers").json()
    pid = next(p["id"] for p in papers if p["md_status"] != "available")
    r = client.post(f"/api/convert/{pid}")
    assert r.status_code == 501, r.text
    assert "not configured" in r.json()["error"]["message"].lower()
    jobs = client.get("/api/jobs").json()
    assert jobs[0]["kind"] == "convert_md" and jobs[0]["status"] == "not_configured"


def test_download_cdp_not_configured_is_honest(client, papers_root):
    _import(client, papers_root)
    pid = client.get("/api/papers").json()[0]["id"]
    # pdf already available -> short-circuit honest answer
    r = client.post(f"/api/download/{pid}")
    assert r.status_code == 200 and r.json()["status"] == "already_available"


def test_external_search_elsevier_not_configured_is_honest(client, monkeypatch):
    # hermetic: a real key may exist in workspace secrets/ on this machine -
    # simulate its absence so the honest-501 path is tested without network
    import lithub.connectors.elsevier as els
    from lithub.connectors.base import NotConfigured

    def _no_key(path):
        raise NotConfigured("elsevier", "(test) api key file absent")

    monkeypatch.setattr(els, "_key_from_file", _no_key)
    r = client.post("/api/search/external", json={"query": "catalyst"})
    assert r.status_code == 501
    assert "elsevier" in r.json()["error"]["message"].lower()


def test_delete_removes_row_keeps_files(client, papers_root, db):
    _import(client, papers_root)
    pid = _paper_by_folder(client, "2023_Test_catalyst_low_temperature")
    folder = client.get(f"/api/papers/{pid}").json()["folder"]
    pdf = papers_root / folder / "paper.pdf"
    r = client.delete(f"/api/papers/{pid}")
    assert r.status_code == 200
    assert pdf.exists()  # file untouched
    assert all(p["id"] != pid for p in client.get("/api/papers").json())


def test_import_bad_root_errors_cleanly(client):
    r = client.post("/api/import", json={"root": "Z:\\does\\not\\exist"})
    assert r.status_code == 400
