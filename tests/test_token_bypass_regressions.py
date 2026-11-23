"""Regressions for the LIVE failures of 2026-09-15 (papers #254/#258).

Scenario from the error log: ASME token_bypass navigates to the watermarked
url; Chrome itself downloads the pdf (always_open_pdf_externally prefs) but
the code's plain-HTTP re-fetch answers text/html (no browser session) and
the old flow declared ERROR while the user was watching the file land.
"""
from pathlib import Path

from lithub.connectors.cdp_publishers._base import token_bypass_flow


class FakeDL:
    """Mimics the CDP downloader primitives with the live failure pattern:
    evaluate answers urls, http_fetch gets an HTML login page, and Chrome's
    own download lands only during the LONG wait (180s), not the 10s one."""

    def __init__(self, chrome_lands: bool):
        self.chrome_lands = chrome_lands
        self.wait_calls: list[int] = []

    def evaluate(self, ws, js, timeout=30):
        if "location.href" in js:
            return ("https://watermark02.silverchair.com/"
                    "v001t01a002-tbts2013-2019.pdf?token=AQEC")
        # resolve_pdf_href poll: "href\nselector"
        return ("https://asmedigitalcollection.asme.org/proceedings-pdf/"
                "test.pdf\na.article-pdfLink")

    def navigate(self, ws, url, timeout=60):
        pass

    def http_fetch_pdf(self, url, download_dir):
        # no browser session -> silverchair serves the HTML login page
        return None, "not-a-pdf (text/html; charset=utf-8)"

    def wait_new_pdf(self, pre_existing, download_dir, timeout, tick=None):
        self.wait_calls.append(timeout)
        if self.chrome_lands and timeout >= 180:
            return Path("C:/fake/incoming/v001t01a002-tbts2013-2019.pdf")
        return None


def _ctx():
    return {"download_dir": "C:/fake/dl", "page_timeout": 60,
            "verify_timeout": 300, "download_timeout": 480,
            "pre_existing": set(), "doi": "10.1115/tbts2013-2019",
            "report": lambda s: None}


def test_254_chrome_downloads_but_http_fails_must_be_downloaded():
    dl = FakeDL(chrome_lands=True)
    out = token_bypass_flow(dl, None, _ctx(), ["a.article-pdfLink"])
    assert out["status"] == "downloaded", f"regression: {out}"
    assert "chrome-direct" in out["via"]
    # the long chrome wait must actually have been attempted
    assert 180 in dl.wait_calls


def test_254_when_chrome_also_fails_the_error_says_so():
    dl = FakeDL(chrome_lands=False)
    out = token_bypass_flow(dl, None, _ctx(), ["a.article-pdfLink"])
    assert out["status"] == "error"
    assert "chrome download also did not land" in out["reason"]
    # both the 10s chrome-direct window and the 180s wait were given
    assert 10 in dl.wait_calls and 180 in dl.wait_calls
