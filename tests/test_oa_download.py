"""The OA (plain-HTTP) download path must apply the same two guards as the
CDP path: magic bytes AND a complete pdf.

Live 2026-09-17, paper #282: OpenAlex handed back a doi.org LANDING page as
the "OA url"; 96 KB of HTML was written to disk and marked available, and
every MinerU conversion then failed on it.
"""
import pytest

import lithub.main as m

GOOD = b"%PDF-1.4\n" + b"y" * 4096 + b"\n%%EOF\n"
HEAD = b"%PDF-1.5\n" + b"x" * 4096          # truncated: no %%EOF


class FakeResp:
    """Mimics requests' streaming body: iter_content ADVANCES an internal
    cursor, so a second call continues instead of replaying from the top
    (the real thing is a consumed urllib3 stream)."""

    def __init__(self, data, content_type="application/pdf"):
        self._data = data
        self._pos = 0
        self.headers = {"content-type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, n):
        while self._pos < len(self._data):
            chunk = self._data[self._pos:self._pos + n]
            self._pos += len(chunk)
            yield chunk


def _patch(monkeypatch, data, content_type="application/pdf"):
    monkeypatch.setattr("requests.get",
                        lambda *a, **k: FakeResp(data, content_type))


def test_landing_page_is_rejected(monkeypatch, tmp_path):
    """A non-pdf body must raise so the caller falls back to CDP."""
    _patch(monkeypatch, b"<!DOCTYPE html><html><body>Sign in</body>",
           "text/html")
    dest = tmp_path / "p.pdf"
    with pytest.raises(ValueError, match="not a pdf"):
        m._download_http("https://doi.org/10.1/xyz", dest)
    assert not dest.exists()


def test_truncated_pdf_is_rejected(monkeypatch, tmp_path):
    _patch(monkeypatch, HEAD)
    dest = tmp_path / "p.pdf"
    with pytest.raises(ValueError, match="incomplete"):
        m._download_http("https://example.org/a.pdf", dest)
    assert not dest.exists()          # the half file must not be left behind


def test_complete_pdf_is_accepted(monkeypatch, tmp_path):
    _patch(monkeypatch, GOOD)
    dest = tmp_path / "p.pdf"
    out = m._download_http("https://example.org/a.pdf", dest)
    assert out == dest and dest.read_bytes() == GOOD
