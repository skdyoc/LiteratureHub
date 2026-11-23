"""Safe markdown rendering: whitelist, relative-image-only, no injection."""
from __future__ import annotations

from lithub.mdrender import render_markdown


def test_relative_image_allowed_and_rewritten():
    html = render_markdown("![fig](images/abc123.jpg)", 7)
    assert 'src="/api/papers/7/images/abc123.jpg"' in html


def test_absolute_path_image_rejected():
    html = render_markdown("![x](C:/evil/abs.jpg)", 1)
    assert "<img" not in html


def test_parent_traversal_rejected():
    html = render_markdown("![x](images/../../secret.jpg)", 1)
    assert "<img" not in html


def test_http_image_rejected():
    html = render_markdown("![x](https://evil.example/a.jpg)", 1)
    assert "<img" not in html


def test_script_never_survives():
    html = render_markdown("hello <script>alert(1)</script> world", 1)
    assert "<script" not in html
    # either fully removed by the md parser or stripped by the sanitizer;
    # in both cases nothing executable may remain
    assert "onload" not in html.lower()


def test_raw_html_script_block_skipped():
    md = 'before\n\n<script>window.x=1</script>\n\nafter'
    html = render_markdown(md, 1)
    assert "window.x=1" not in html or "&lt;script&gt;" not in html


def test_onclick_attribute_stripped():
    md = '<p onclick="steal()">clickable</p>'
    html = render_markdown(md, 1)
    assert "onclick" not in html
    assert "clickable" in html


def test_javascript_href_stripped():
    md = "[click](javascript:alert(1))"
    html = render_markdown(md, 1)
    assert "javascript:" not in html


def test_backslash_image_rejected():
    html = render_markdown("![x](images\\\\..\\\\evil.jpg)", 1)
    assert "<img" not in html


def test_tables_and_headings_render():
    md = "# Title\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    html = render_markdown(md, 1)
    assert "<h1>" in html and "<table>" in html
