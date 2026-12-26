"""Long-path (>MAX_PATH) scanning tests - the real-tree regression where 42
pdfs under 265-363 char conversion dirs were silently skipped by os.walk."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from lithub.importer import import_root
from lithub import scanner

pytestmark = pytest.mark.skipif(os.name != "nt", reason="windows long paths")

SEG = "Very_Long_Segment_" + "x" * 60  # ~78 chars per level


def _deep(tmp_path: Path, levels: int) -> Path:
    """Create a nested dir whose absolute path exceeds MAX_PATH (260)."""
    inner = tmp_path
    for i in range(levels):
        inner = inner / f"{SEG}_{i}"
    lp = scanner.longpath(inner)
    lp.mkdir(parents=True, exist_ok=True)
    return lp


def test_longpath_dir_is_actually_long(tmp_path):
    deep = _deep(tmp_path, 4)
    assert len(str(deep)) > 260


def test_scanner_finds_files_beyond_maxpath(tmp_path, db):
    deep = _deep(tmp_path, 4)
    (deep / "full.md").write_text("# Deep Paper Title\n\ndeep body marker deeptext\n",
                                  encoding="utf-8")
    (deep / "abcd1234_origin.pdf").write_bytes(b"%PDF-deep")
    (deep / "images").mkdir()
    (deep / "images" / "i.jpg").write_bytes(b"\xff\xd8 deep")

    groups, pdfs, _ = scanner.walk_candidates(tmp_path)
    assert len(groups) == 1 and groups[0].full_md is not None

    report = import_root(tmp_path, db, enrich=False)
    assert len(report.papers) == 1 and not report.errors
    row = db.list_papers()[0]
    assert row["pdf_status"] == "available" and row["md_status"] == "available"
    assert row["id"] in db.search("deeptext")

    # stored paths: prefix kept only for genuinely long ones, stripped otherwise
    rows = [dict(r) for r in db._conn.execute(
        "SELECT path, rel_path FROM files WHERE paper_id=?", (row["id"],))]
    long_stored = [r for r in rows if str(r["path"]).startswith("\\\\?\\")]
    short_stored = [r for r in rows if not str(r["path"]).startswith("\\\\?\\")]
    # the deep files themselves exceed MAX_PATH -> keep prefix; nothing short here
    assert len(long_stored) >= 2
    # mixed tree: a short sibling file keeps the clean form
    flat = tmp_path / "文献"
    flat.mkdir()
    (flat / "2020_Short_paper.pdf").write_bytes(b"%PDF-short")
    import_root(tmp_path, db, enrich=False)
    clean = [dict(r) for r in db._conn.execute(
        "SELECT path FROM files WHERE rel_path='2020_Short_paper.pdf'")]
    assert clean and not str(clean[0]["path"]).startswith("\\\\?\\")


def test_storage_path_strips_only_safe_lengths():
    long_p = "\\\\?\\C:\\" + "d" * 300
    assert str(scanner.storage_path(long_p)).startswith("\\\\?\\")
    short_p = "\\\\?\\C:\\normal\\file.txt"
    assert str(scanner.storage_path(short_p)) == "C:\\normal\\file.txt"


def test_landing_long_root_images_dir(client, tmp_path):
    """2.0 asset layout under a long data root: {asset_id}.md and
    {asset_id}_images/ must use the existing \\\\?\\ long-path rules so mkdir
    and file writes beyond the 248/260 cliffs still work."""
    import lithub.main as m
    from lithub import managed_v2 as mv2
    from lithub import pathnorm

    # Build a data root long enough that root/data/mineru/{asset}_images > 248
    deep = (tmp_path / ("LongRoot_" + "R" * 60) / ("Nested_" + "N" * 60))
    lp_deep = Path(pathnorm.add_long_prefix(str(deep)))
    lp_deep.mkdir(parents=True, exist_ok=True)
    assert len(str(deep)) > 180
    old_root = m.cfg.root
    m.cfg.root = deep
    try:
        pid, _ = m.db.upsert_paper("long/asset/paper", import_root="test")
        src = tmp_path / "full.md"
        src.write_text("# long root landing\n\nbody", encoding="utf-8")
        idir = tmp_path / "images"
        idir.mkdir(exist_ok=True)
        imgs = []
        for i in range(2):
            f = idir / f"fig{i}.jpg"
            f.write_bytes(b"\xff\xd8jpg" + bytes([i]))
            imgs.append(f)
        landed = mv2.land_mineru_artifacts(m.cfg, m.db, pid, src, imgs)
        md, image_dir = landed["md_path"], landed["image_dir"]
        assert str(md).startswith("\\\\?\\") and len(str(md)) > 240
        assert Path(str(md)).is_file() and landed["images"] == 2
        assert image_dir is not None and str(image_dir).startswith("\\\\?\\")
        assert Path(str(image_dir)).is_dir()
        assert len(list(Path(str(image_dir)).glob("*"))) == 2
    finally:
        m.cfg.root = old_root
