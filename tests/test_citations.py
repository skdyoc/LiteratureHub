"""Citation export tests: BibTeX + GB/T 7714 correctness."""
from __future__ import annotations

from lithub.citations import to_bibtex, to_gbt7714

ARTICLE = {
    "authors": ["Alex Rivera", "Bailey Chen"], "title": "Thermal performance of a catalyst",
    "journal": "Physics of Fluids", "year": 2023, "volume": "35", "issue": "7",
    "pages": "076120", "doi": "10.1063/5.0000000",
}
THESIS = {
    "authors": ["张三"], "title": "基于遗传算法的图像分割参数优化方法",
    "journal": "硕士学位论文", "year": 2018,
}
CONF = {
    "authors": ["S. Q. Smith"], "title": "Statistical methods for longitudinal surveys",
    "journal": "10th Annual Methods Conference", "year": 1972,
    "doi": "10.2514/6.1972-00",
}


def test_bibtex_article():
    b = to_bibtex(ARTICLE)
    assert b.startswith("@article{")
    assert "author = {Rivera, Alex and Chen, Bailey}" in b
    assert "journal = {Physics of Fluids}" in b
    assert "pages = {076120}" in b  # single page unchanged
    assert "doi = {10.1063/5.0000000}" in b
    assert "number = {7}" in b  # issue -> number
    assert "alexrivera2023thermal" in b.split("{")[1].split(",")[0]


def test_bibtex_thesis_and_conference_types():
    t = to_bibtex(THESIS)
    assert t.startswith("@mastersthesis{")
    assert "type = {硕士学位论文}" in t
    d = dict(THESIS, journal="博士学位论文")
    assert to_bibtex(d).startswith("@phdthesis{")
    c = to_bibtex(CONF)
    assert c.startswith("@inproceedings{")
    assert "booktitle = {10th Annual Methods Conference}" in c


def test_bibtex_escapes_specials():
    risky = dict(ARTICLE, title="A & B 100% ${special}")
    b = to_bibtex(risky)
    assert "\\&" in b and "\\%" in b and "\\$" in b


def test_bibtex_pages_en_dash():
    b = to_bibtex(dict(ARTICLE, pages="120-130"))
    assert "pages = {120--130}" in b


def test_gbt7714_article():
    g = to_gbt7714(ARTICLE)
    assert g.startswith("Alex Rivera, Bailey Chen. ")
    assert "[J]. Physics of Fluids, 2023, 35(7): 076120." in g
    assert "DOI:10.1063/5.0000000." in g


def test_gbt7714_thesis_and_conference():
    g = to_gbt7714(THESIS)
    assert "[D]" in g and "硕士学位论文. 2018." in g
    g2 = to_gbt7714(CONF)
    assert "[C]" in g2 and "10th Annual Methods Conference, 1972." in g2


def test_gbt7714_author_truncation():
    many = dict(ARTICLE, authors=["A Author", "B Author", "C Author", "D Author"])
    assert to_gbt7714(many).startswith("A Author, B Author, C Author, et al")
    zh = dict(THESIS, authors=["甲一", "乙二", "丙三", "丁四"])
    assert to_gbt7714(zh).startswith("甲一, 乙二, 丙三, 等")


def test_citation_endpoints(client, papers_root):
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    pid = next(p["id"] for p in client.get("/api/papers").json()
               if p["folder"] == "2023_Test_catalyst_low_temperature")
    r = client.get(f"/api/papers/{pid}/cite?format=bibtex")
    assert r.status_code == 200
    assert r.json()["text"].startswith("@article{")
    r = client.get(f"/api/papers/{pid}/cite?format=gbt7714")
    assert "[J]" in r.json()["text"]
    # invalid format rejected
    assert client.get(f"/api/papers/{pid}/cite?format=apa").status_code == 422
    assert client.get("/api/papers/999999/cite").status_code == 404


def test_bulk_citation_export(client, papers_root):
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    ids = [p["id"] for p in client.get("/api/papers").json()][:2]
    r = client.get(f"/api/export/citations?ids={','.join(map(str, ids))}&format=bibtex")
    assert r.status_code == 200
    assert r.text.count("@") >= 2
    assert r.headers["content-disposition"].startswith("attachment")
    r2 = client.get(f"/api/export/citations?ids={','.join(map(str, ids))}&format=gbt7714")
    assert "[J]" in r2.text or "[D]" in r2.text
    assert client.get("/api/export/citations?ids=abc").status_code == 422
