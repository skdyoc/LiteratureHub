"""Local pdf integrity rule (lithub.pdfcheck) and the cut-off stubs it catches.

Calibrated on the authoritative library: the two truncated papers (#203/#302)
were 3.6 KB heads of 4 MB files, and both carried a `startxref 0 %%EOF` plus
another ~2 KB of objects AFTER it - so "contains %%EOF" accepted them, the
conversion then failed with MinerU's "parsing failed", and nothing pointed at
the real cause. The trailer has to sit AT the end of the file.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from lithub import pdfcheck

BODY = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n" + b"object body bytes\n" * 200
GOOD = BODY + b"startxref\n1234\n%%EOF\n"
#: the published stub shape: a "trailer" 2 KB before the end of a cut-off file
STUB = BODY + b"startxref\n0\n%%EOF\n" + b"more objects follow\n" * 200


def _f(tmp_path: Path, name: str, body: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(body)
    return p


def test_complete_pdf_passes(tmp_path):
    assert pdfcheck.is_complete(_f(tmp_path, "good.pdf", GOOD))


def test_trailing_whitespace_after_trailer_passes(tmp_path):
    assert pdfcheck.is_complete(_f(tmp_path, "pad.pdf", GOOD + b"\r\n   \n"))


def test_stub_with_buried_trailer_is_incomplete(tmp_path):
    p = _f(tmp_path, "stub.pdf", STUB)
    assert not pdfcheck.is_complete(p)
    assert "cut off" in pdfcheck.describe(p)


def test_tiny_pdf_is_incomplete(tmp_path):
    p = _f(tmp_path, "tiny.pdf", b"%PDF-1.4\n%%EOF\n")
    assert not pdfcheck.is_complete(p)
    assert "too small" in pdfcheck.describe(p)


def test_non_pdf_is_incomplete(tmp_path):
    p = _f(tmp_path, "page.html", b"<html>" + b"x" * 4000)
    assert not pdfcheck.is_complete(p)


def test_missing_file_is_incomplete(tmp_path):
    p = tmp_path / "does-not-exist.pdf"
    assert not pdfcheck.is_complete(p)
    assert "unreadable" in pdfcheck.describe(p)


def test_trailer_window_tolerance_is_exact(tmp_path):
    """Junk after a valid trailer is tolerated right up to the window, then
    the file counts as mis-assembled - documents where the cliff sits."""
    edge = pdfcheck.TRAILER_WINDOW - len(pdfcheck.TRAILER)
    inside = _f(tmp_path, "inside.pdf", GOOD + b"x" * (edge - 1))
    outside = _f(tmp_path, "outside.pdf", GOOD + b"x" * (edge + 1))
    assert pdfcheck.is_complete(inside)
    assert not pdfcheck.is_complete(outside)


def test_cdp_uses_the_shared_rule(tmp_path):
    from lithub.connectors.cdp import CdpDownloader
    assert CdpDownloader._pdf_is_complete(_f(tmp_path, "a.pdf", GOOD))
    assert not CdpDownloader._pdf_is_complete(_f(tmp_path, "b.pdf", STUB))


def test_oa_download_style_error_names_the_reason(tmp_path):
    """The failure reason surfaced to the user must say WHY (the OA path and
    the CDP http-fetch both report it)."""
    assert "%%EOF" in pdfcheck.describe(_f(tmp_path, "c.pdf", b"%PDF-1.4\n" * 300))


# ---- the 831-byte-gap stub (2026-11-09, papers #331/#473) ------------------

#: the live stub: a LINEARIZED header promising 15.5 MB, only 3.8 KB on disk,
#: and its stub trailer sitting 831 B before EOF - inside TRAILER_WINDOW, so
#: the gap test alone called it complete while it had 0 pages.
LINEARIZED_STUB = (
    b"%PDF-1.4\n%\xe7\xf3\xcf\xd3\n592 0 obj\n<</N 17\n/T 15553788\n/O 595\n"
    b"/H [ 3231\n1169\n]\n/L 15565672\n/E 142843\n/Linearized 1\n>>\nendobj\n"
    + b"0000003035 00000 n \n" * 150
    + b"startxref\n3017\n%%EOF\n" + b"\x83\x84\x85\x87\x92" * 166
)


def test_linearized_header_that_promises_more_than_arrived_is_incomplete(tmp_path):
    p = _f(tmp_path, "lin.pdf", LINEARIZED_STUB)
    assert not pdfcheck.is_complete(p)
    assert "/L" in pdfcheck.describe(p)


def test_chinese_journal_trailing_xml_still_passes(tmp_path):
    """Chinese journals (WebFastLoad) append a ~170-byte FileProperty XML
    AFTER %%EOF; that is healthy and must not be rejected."""
    tail = b"\n%%EOF\nWebFastLoad\xef\xbb\xbf<FileProperty><Title>x</Title></FileProperty>"
    assert pdfcheck.is_complete(_f(tmp_path, "cn.pdf", BODY + tail))
