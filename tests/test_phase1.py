"""Phase-1 scanner tests: heterogeneous tree layouts, name styles, linkage,
api-usage accounting."""
from __future__ import annotations

import zipfile
from pathlib import Path

from lithub import scanner
from lithub.importer import import_root


# ---------------- name parsing: the four observed filename styles ------------

def test_parse_name_year_title():
    p = scanner.parse_name("1959_Effectiveness_of_Peer_Review_at_Large_Scale")
    assert p.style == "year_title" and p.year == 1959 and p.confidence == 0.55
    assert p.title == "Effectiveness of Peer Review at Large Scale"


def test_parse_name_seq_author_year():
    p = scanner.parse_name("01_Navarro_2025_2025_Numerical_analysis_of_catalytic_flow")
    assert p.year == 2025
    assert p.authors == ["Navarro"]
    assert p.title == "Numerical analysis of catalytic flow"


def test_parse_name_seq_plain_fallback():
    p = scanner.parse_name("08b_some_title_without_year")
    assert p.style == "seq_fallback" and p.title == "some title without year"


def test_parse_name_chinese_author():
    p = scanner.parse_name("基于遗传算法的图像分割参数优化方法_张三")
    assert p.style == "chinese_author"
    assert p.title == "基于遗传算法的图像分割参数优化方法"
    assert p.authors == ["张三"]


def test_parse_name_chinese_caj2pdf_suffix():
    p = scanner.parse_name("大型桥梁结构健康监测方案设计_李四_caj2pdf")
    assert p.title == "大型桥梁结构健康监测方案设计"
    assert p.authors == ["李四"]


def test_parse_name_chinese_plain():
    p = scanner.parse_name("基于分布式架构的高可用易扩展大型数据平台研制与示范1.16")
    assert p.style == "chinese_plain" and p.confidence == 0.4


def test_strip_machine_suffix():
    assert scanner.strip_machine_suffix(
        "基于深度学习的研究_吴允安.pdf-38684ab7-bbe9-4f5e-b55b-64fb6b89cee9"
    ) == "基于深度学习的研究_吴允安"


# ---------------- heterogeneous tree scanning + linkage -----------------------

def _make_hetero_tree(root: Path) -> None:
    # layout D: flat pdf collection with YYYY_Title names
    lit = root / "某次汇报" / "文献"
    lit.mkdir(parents=True)
    (lit / "1959_Effectiveness_of_Peer_Review_at_Large_Scale.pdf").write_bytes(b"%PDF-1959")
    (lit / "1972_Statistical_methods_for_longitudinal_surveys.pdf").write_bytes(b"%PDF-1972")
    # layout B: md tree keyed by pdf stem, with an inner dir holding full.md
    inner = root / "某次汇报" / "md" / "1959_Effectiveness_of_Peer_Review_at_Large_Scale" / "2026_10.1088_x"
    inner.mkdir(parents=True)
    (inner / "full.md").write_text(
        "# Effectiveness of Peer Review at Large Scale\n\nSome body text marker markertoken.\n",
        encoding="utf-8")
    (inner / "images").mkdir()
    (inner / "images" / "a.jpg").write_bytes(b"\xff\xd8 jpg")
    # layout C: mineru uuid dir (self-contained, chinese title, own origin pdf)
    mu = root / "另一次汇报" / "文献" / "mineru" / "基于遗传算法的优化_张三.pdf-806296cb-d013-45d7-a5c4-1ad36be2a36a"
    mu.mkdir(parents=True)
    (mu / "full.md").write_text("# 基于遗传算法的优化\n\n中文正文内容 geneticxyz。\n",
                                encoding="utf-8")
    (mu / "806296cb_origin.pdf").write_bytes(b"%PDF-origin")
    (mu / "layout.json").write_text("{}", encoding="utf-8")
    # layout D variant: seq-prefixed reference pdf (no md counterpart)
    ppt = root / "另一次汇报" / "PPT引用文献"
    ppt.mkdir(parents=True)
    (ppt / "01_Navarro_2025_2025_Numerical_analysis_of_catalytic_flow.pdf").write_bytes(b"%PDF-seq")
    # excluded tool dirs must contribute nothing
    nm = root / "另一次汇报" / "node_modules"
    nm.mkdir()
    (nm / "evil.pdf").write_bytes(b"%PDF-evil")
    dot = root / ".playwright-cli"
    dot.mkdir()
    (dot / "evil2.pdf").write_bytes(b"%PDF-evil2")


def test_walk_and_link_hetero_tree(tmp_path: Path):
    _make_hetero_tree(tmp_path)
    groups, pdfs, stats = scanner.walk_candidates(tmp_path)
    # 2 groups: the md-tree group + the mineru group; node_modules excluded
    assert len(groups) == 2
    assert stats["excluded_dirs"] >= 2
    # 3 pdf candidates: two flat + one seq-prefixed (mineru origin.pdf is inside its group)
    flat = sorted(p.stem for p in pdfs)
    assert flat == ["01_Navarro_2025_2025_Numerical_analysis_of_catalytic_flow",
                    "1959_Effectiveness_of_Peer_Review_at_Large_Scale",
                    "1972_Statistical_methods_for_longitudinal_surveys"]

    plans = scanner.link(pdfs, groups)
    by_key = {p.key: p for p in plans}
    # pdf linked to the md tree via stem equality
    k1959 = "某次汇报/文献/1959_Effectiveness_of_Peer_Review_at_Large_Scale"
    assert by_key[k1959].group is not None
    assert by_key[k1959].match["method"] == "stem-equality"
    # 1972 has no md -> no link
    k1972 = "某次汇报/文献/1972_Statistical_methods_for_longitudinal_surveys"
    assert by_key[k1972].group is None and by_key[k1972].match == {}
    # mineru group standalone (own key incl. uuid dir name)
    mu_key = [k for k in by_key if "张三" in k]
    assert len(mu_key) == 1 and by_key[mu_key[0]].group is not None
    assert by_key[mu_key[0]].group.full_md is not None


def test_import_hetero_tree_end_to_end(db, tmp_path):
    _make_hetero_tree(tmp_path)
    report = import_root(tmp_path, db, enrich=False)
    assert len(report.papers) == 4 and not report.errors
    assert report.scan_stats["linked"] == 1

    by_folder = {r["folder"]: r for r in db.list_papers()}
    k1959 = "某次汇报/文献/1959_Effectiveness_of_Peer_Review_at_Large_Scale"
    linked = by_folder[k1959]
    assert linked["pdf_status"] == "available" and linked["md_status"] == "available"
    assert linked["year"] == 1959
    assert linked["title"].startswith("Effectiveness of Peer Review")
    kinds = {r["kind"] for r in db._conn.execute(
        "SELECT kind FROM files WHERE paper_id=?", (linked["id"],))}
    assert {"pdf", "md", "image"} <= kinds
    # FTS body from the linked md
    assert linked["id"] in db.search("markertoken")

    mu = next(r for f, r in by_folder.items() if "张三" in f)
    assert mu["title"] == "基于遗传算法的优化"
    assert mu["authors"] == ["张三"]
    assert mu["pdf_status"] == "available" and mu["md_status"] == "available"
    assert mu["id"] in db.search("geneticxyz")

    seq = by_folder["另一次汇报/PPT引用文献/01_Navarro_2025_2025_"
                      "Numerical_analysis_of_catalytic_flow"]
    assert seq["year"] == 2025 and seq["authors"] == ["Navarro"]
    assert seq["title"] == "Numerical analysis of catalytic flow"

    # idempotent second pass
    second = import_root(tmp_path, db, enrich=False)
    assert all(not p.created for p in second.papers)
    assert len(db.list_papers()) == 4


def test_import_never_mutates_hetero_tree(db, tmp_path):
    import hashlib
    tree = tmp_path / "tree"          # keep the db (tmp_path/library.db) outside
    _make_hetero_tree(tree)

    def snap():
        out = {}
        for p in sorted(tree.rglob("*")):
            if p.is_file():
                out[str(p.relative_to(tree))] = (
                    p.stat().st_size, p.stat().st_mtime,
                    hashlib.sha256(p.read_bytes()).hexdigest())
        return out
    before = snap()
    import_root(tree, db, enrich=False)
    import_root(tree, db, enrich=False)
    assert snap() == before


# ---------------- api usage accounting ----------------------------------------

def test_api_usage_recorded(db, papers_root, monkeypatch):
    from lithub.connectors import crossref as cr, openalex as oa
    monkeypatch.setattr(cr, "query_by_title",
                        lambda t, mailto=None, timeout=25: [])
    monkeypatch.setattr(oa, "get_by_doi",
                        lambda doi, mailto=None: None)
    import_root(papers_root, db, enrich=True)  # 3 papers
    usage = db.api_usage_stats()
    assert usage.get("crossref", 0) == 3   # one call per paper
    assert usage.get("openalex", 0) >= 0   # only papers with a doi
