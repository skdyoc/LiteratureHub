"""Publisher strategy registry: domain suffix resolution and auto-discovery."""
import time as _real_time
from pathlib import Path

import pytest

from lithub.connectors.cdp_publishers._base import (
    PublisherRegistry,
    make_strategy,
)


def _noop(dl, ws, ctx):
    return {"status": "x"}


def test_register_and_exact_resolve():
    r = PublisherRegistry()
    s = make_strategy("mdpi", ("mdpi.com",), _noop)
    r.register(s)
    assert r.resolve("www.mdpi.com") is s
    assert r.resolve("mdpi.com") is s


def test_subdomain_and_miss():
    r = PublisherRegistry()
    r.register(make_strategy("iop", ("iopscience.iop.org",), _noop))
    assert r.resolve("iopscience.iop.org") is not None
    assert r.resolve("aip.org") is None            # miss -> generic fallback
    # suffix must be dot-bounded: evil host must NOT match
    assert r.resolve("evil-iopscience.iop.org") is None


def test_first_match_wins():
    r = PublisherRegistry()
    s1 = make_strategy("sciencedirect", ("sciencedirect.com",), _noop)
    r.register(s1)
    r.register(make_strategy("elsevier-catchall", ("sciencedirect.com",), _noop))
    assert r.resolve("www.sciencedirect.com") is s1


def test_collect_discovers_every_publisher():
    from lithub.connectors.cdp_publishers import collect
    reg = collect()
    names = {s.name for s in reg._strategies}
    assert {"mdpi", "sage", "sage_cn", "aiaa", "copernicus", "springer",
            "aip", "iop", "sciencedirect", "asme", "wiley", "ssrn",
            "spie", "cambridge", "techscience", "frontiers", "nature",
            "acta_imeko", "repqj", "ees", "pan", "rwth", "hkxb", "abcm",
            "kqdlxxb", "sigma", "ijser", "cnki", "ieee"} <= names


@pytest.mark.parametrize("name,doi_host", [
    ("mdpi", "www.mdpi.com"),
    ("sage", "journals.sagepub.com"),
    ("sage_cn", "sage.cnpereading.com"),
    ("spie", "www.spiedigitallibrary.org"),
    ("cambridge", "www.cambridge.org"),
    ("techscience", "www.techscience.com"),
    ("frontiers", "www.frontiersin.org"),
    ("nature", "www.nature.com"),
    ("acta_imeko", "acta.imeko.org"),
    ("repqj", "repqj.com"),
    ("ees", "www.energyequipsys.com"),
    ("pan", "journals.pan.pl"),
    ("rwth", "publications.rwth-aachen.de"),
    ("hkxb", "hkxb.buaa.edu.cn"),
    ("abcm", "abcm.org.br"),
    ("kqdlxxb", "kqdlxxb.xml-journal.net"),
    ("sigma", "sigma-not.pl"),
    ("ijser", "www.ijser.in"),
    ("cnki", "kns.cnki.net"),
    ("ieee", "ieeexplore.ieee.org"),
    ("aiaa", "arc.aiaa.org"),
    ("copernicus", "wes.copernicus.org"),
    ("springer", "link.springer.com"),
    ("aip", "pubs.aip.org"),
    ("iop", "iopscience.iop.org"),
    ("sciencedirect", "www.sciencedirect.com"),
    ("asme", "asmedigitalcollection.asme.org"),
    ("wiley", "onlinelibrary.wiley.com"),
    ("ssrn", "papers.ssrn.com"),
])
def test_expected_publisher_domain(name, doi_host):
    from lithub.connectors.cdp_publishers import collect
    s = collect().resolve(doi_host)
    assert s is not None, f"{doi_host} should resolve"
    assert s.name == name


def test_unobtainable_domains_use_dot_boundary():
    """connectors.cdp.unobtainable_domains must match hosts, not substrings."""
    from lithub.connectors.cdp import CdpDownloader
    doms = ("ingentaconnect.com",)
    assert CdpDownloader._host_blocked("www.ingentaconnect.com", doms)
    assert CdpDownloader._host_blocked("ince.publisher.ingentaconnect.com", doms)
    assert not CdpDownloader._host_blocked("ingentaconnect.com.evil.com", doms)
    assert not CdpDownloader._host_blocked("example.com", doms)
    assert not CdpDownloader._host_blocked("", doms)


def test_doi_url_overrides_prefix():
    """Broken doi.org records can be routed to the journal's own site."""
    from lithub.connectors.cdp import CdpDownloader
    dl = object.__new__(CdpDownloader)
    dl.doi_url_overrides = {
        "10.7527/": "https://hkxb.buaa.edu.cn/CN/{doi}",
    }
    assert dl._doi_url("10.7527/s1000-0000.2014.0000") == (
        "https://hkxb.buaa.edu.cn/CN/10.7527/s1000-0000.2014.0000")
    assert dl._doi_url("10.9999/other") == "https://doi.org/10.9999/other"


def test_challenge_kind_detects_human_verification():
    from lithub.connectors.cdp import CdpDownloader
    k = CdpDownloader._challenge_kind
    assert k("Just a moment...", "", "") == "cloudflare"
    assert k("", "Verify you are human", "") == "cloudflare"
    # Generic "请稍候" alone is NOT a challenge (loading pages use it).
    assert k("请稍候...", "", "") == ""
    assert k("", "Are you a robot? Please confirm you are a human by "
                 "completing the captcha challenge below.", "") == "cloudflare"
    assert k("", "", "<script src='/_Incapsula_Resource'></script>") == "imperva"
    assert k("", "Press & Hold", "") == "perimeterx"
    assert k("", "", '<iframe src="https://hcaptcha.com/x"></iframe>') == "hcaptcha"
    assert k("", "", "<script>window._cf_chl_opt={}</script>") == "cloudflare"
    # Vendor scripts alone are NOT a challenge (IOP ships perfdrive on every
    # normal article page; AWS WAF/DataDome/Kasada scripts also persist).
    assert k("", "", "<script src='https://validate.perfdrive.com/x'></script>") == ""
    assert k("", "", "<script src='/awswaf/challenge.js'></script>") == ""
    assert k("", "", "<script>window.x_kpsdk = 1</script>") == ""
    assert k("", "", '<iframe src="https://captcha.awswaf.com/x"></iframe>') == "awswaf"
    assert k("", "Please stand by", "") == "kasada"
    assert k("", "Pardon Our Interruption", "") == "radware"
    assert k("", "", "<script src='/sec-cpt/x.js'></script>") == "akamai"
    # Chinese widget scripts/iframes can sit on healthy pages; only the
    # PROBE selector matching an actual challenge DOM counts.
    assert k("", "", "<script src='https://static.geetest.com/x.js'></script>") == ""
    assert k("", "", '<iframe src="https://tcaptcha.qq.com/x"></iframe>') == ""
    assert k("安全验证", "", "") == "chinese"
    assert k("", "正文提到人机验证/安全验证等词，但这是文章内容", "") == ""
    assert k("Normal article title", "ordinary abstract text", "<html></html>") == ""


# ---- SSRN: preprint repository added 2026-09-18 (paper #243) ---------------

class _SsrnPage:
    """Fake of the live article page: the delivery href is RELATIVE in the
    HTML and the DOM resolves it to /sol3/Delivery.cfm/... . The click is the
    only route that delivers - a plain fetch answers an HTML login page."""

    REL = ("Delivery.cfm/21109402-1713-4bcd-9a80-201479bf6db7-MECA.pdf"
           "?abstractid=0000000&mirid=1")
    ABS = "https://papers.ssrn.com/sol3/" + REL

    def __init__(self, has_button: bool = True, pdf_lands: bool = True,
                 notice_on_click: bool = True):
        self.has_button, self.pdf_lands = has_button, pdf_lands
        self.notice_on_click = notice_on_click
        self.integrity_notice = False
        self.clicked: list[str] = []
        self.http_tries: list[str] = []

    def evaluate(self, ws, js, timeout=30):
        if "location.origin" in js:
            return "https://papers.ssrn.com"
        if "location.href" in js:
            return ("https://papers.ssrn.com/sol3/Data_Integrity_Notice.cfm"
                    "?abid=0000000") if self.integrity_notice else self.URL
        if "click" in js:                      # click_js
            if not self.has_button:
                return "none"
            self.clicked.append(js)
            self.integrity_notice = self.notice_on_click
            return 'clicked:a.button-link[href*="Delivery.cfm"]'
        if "querySelector" in js:              # resolve_pdf_href poll
            if not self.has_button:
                return ""
            return f'{self.ABS}\na.button-link[href*="Delivery.cfm"]'
        return ""

    URL = "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=0000000"

    def http_fetch_pdf(self, url, download_dir):
        self.http_tries.append(url)
        return None, "not-a-pdf (text/html; charset=utf-8)"

    def wait_new_pdf(self, pre_existing, download_dir, timeout, tick=None):
        if self.pdf_lands and self.clicked:
            return Path("C:/fake/incoming/ssrn-0000000.pdf")
        return None


def _ssrn_ctx(download_timeout: float = 8.0):
    """Short download window: the loop must be exercised, not sat in."""
    return {"download_dir": "C:/fake/dl", "chrome_download_dir": "C:/fake/inc",
            "page_timeout": 60, "verify_timeout": 180,
            "download_timeout": download_timeout,
            "pre_existing": {}, "doi": "10.2139/ssrn.0000000",
            "report": lambda s: None}


def test_ssrn_clicks_the_delivery_button():
    from lithub.connectors.cdp_publishers import ssrn
    dl = _SsrnPage(pdf_lands=True, notice_on_click=False)
    out = ssrn.run(dl, None, _ssrn_ctx())
    assert out["status"] == "downloaded", out
    assert "Delivery.cfm" in out["via"]
    assert dl.clicked, "the button must be clicked"
    # no pointless anonymous request: SSRN serves that URL only to a session
    assert dl.http_tries == []


def test_ssrn_cleared_session_downloads_even_with_the_gate_armed():
    """The file check must come FIRST: when the notice was already passed in
    this profile the click downloads straight away (that is exactly how the
    first live download of the session behaved)."""
    from lithub.connectors.cdp_publishers import ssrn
    out = ssrn.run(_SsrnPage(pdf_lands=True), None, _ssrn_ctx())
    assert out["status"] == "downloaded", out


def test_ssrn_reports_no_link_when_the_button_is_absent():
    """Not entitled / not logged in -> no delivery button on the page; that
    must surface as no_pdf_link, never as a fake success."""
    from lithub.connectors.cdp_publishers import ssrn
    out = ssrn.run(_SsrnPage(has_button=False), None, _ssrn_ctx())
    assert out["status"] == "no_pdf_link", out
    assert "Delivery.cfm" in out["reason"]


def test_ssrn_click_that_lands_nothing_is_an_error():
    """No gate, no file: an honest error - never a fake success."""
    from lithub.connectors.cdp_publishers import ssrn
    out = ssrn.run(_SsrnPage(pdf_lands=False, notice_on_click=False), None,
                   _ssrn_ctx())
    assert out["status"] == "error"
    assert "no new pdf" in out["reason"]


def test_ssrn_reclicks_while_nothing_lands():
    """A click on a still-loading page is a no-op; the run must click again
    instead of waiting out the whole window on one dead click."""
    from lithub.connectors.cdp_publishers import ssrn
    dl = _SsrnPage(pdf_lands=False, notice_on_click=False)
    out = ssrn.run(dl, None, _ssrn_ctx(download_timeout=ssrn.RETRY_CLICK_EVERY + 4))
    assert out["status"] == "error", out
    assert len(dl.clicked) >= 2, f"expected a re-click, saw {len(dl.clicked)}"


def test_ssrn_data_integrity_notice_asks_for_the_human():
    """Live 2026-09-18: the click navigated to Data_Integrity_Notice.cfm
    (Cloudflare Turnstile) instead of downloading, and the old plain
    click_flow sat out its entire 480s window. It must come back as
    verification_required with Chrome left open - and fast."""
    import time
    from lithub.connectors.cdp_publishers import ssrn
    dl = _SsrnPage(pdf_lands=False)
    started = time.time()
    out = ssrn.run(dl, None, _ssrn_ctx(download_timeout=20))
    assert out["status"] == "verification_required", out
    assert out["keep_chrome_open"] is True
    assert "Data Integrity Notice" in out["reason"]
    assert time.time() - started < 15, "must not wait out the pdf window"


def test_ssrn_selectors_match_the_live_contract():
    """The observed DOM: <a href="Delivery.cfm/...pdf?..." class="button-link
    primary" data-abstract-id="...">Download This Paper</a>."""
    from lithub.connectors.cdp_publishers import ssrn
    assert ssrn.SELECTORS[0] == 'a.button-link[href*="Delivery.cfm"]'
    assert 'a[href*="Delivery.cfm"]' in ssrn.SELECTORS
    assert ssrn.DOMAINS[0] == "papers.ssrn.com"


# ---- panel actions during a flow (live 2026-10-19, paper #271) -------------

def test_report_propagates_human_actions_but_swallows_cosmetic_errors():
    """A 跳过本篇/重试本篇 raised by the progress callback is control flow and
    must escape every strategy. The shared helper used to swallow it, so the
    click was consumed and the download kept going (Wiley #271)."""
    from lithub.connectors.cdp_publishers._base import (
        HumanActionRequested, _report)

    class Skip(HumanActionRequested):
        pass

    def action(stage):
        raise Skip("skip_paper")

    with pytest.raises(Skip):
        _report({"report": action}, "下载中…")

    def boom(stage):
        raise RuntimeError("panel update failed")

    _report({"report": boom}, "下载中…")   # cosmetic failures stay harmless


class _WileyAbsPage:
    """The live no-access case: /doi/pdfdirect/ bounces straight to
    /doi/abs/ and no file will ever land (10.1002/0000000000000.eae032)."""

    def __init__(self):
        self.waited = 0.0

    def navigate(self, ws, url, timeout=60):
        self.url = url

    def evaluate(self, ws, js, timeout=30):
        return ("https://onlinelibrary.wiley.com/doi/abs/"
                "10.1002/0000000000000.eae032")

    def wait_new_pdf(self, pre_existing, download_dir, timeout, tick=None):
        self.waited += timeout
        return None


def test_wiley_no_access_bounce_fails_fast():
    """It used to sit out the full 480s download window on a page that had
    already bounced to /doi/abs/ - the panel looked frozen."""
    import time
    from lithub.connectors.cdp_publishers import wiley
    dl = _WileyAbsPage()
    ctx = {"download_dir": "C:/fake/dl", "page_timeout": 60,
           "download_timeout": 480, "pre_existing": {},
           "doi": "10.1002/0000000000000.eae032",
           "report": lambda s: None}
    started = time.time()
    out = wiley.run(dl, None, ctx)
    assert out["status"] == "error", out
    assert "no access" in out["reason"]
    assert time.time() - started < 15, "must not wait out the pdf window"
    assert dl.waited <= 8.5


# ---- 2026-11-09 batch errors: four host-specific failures -------------------

class _NoSleepTime:
    """Real clock, instant sleep (the flows pace themselves with time.sleep
    between navigation steps - 16s per test otherwise)."""
    @staticmethod
    def time():
        return _real_time.time()

    @staticmethod
    def sleep(_s):
        pass


def test_chromewebdata_is_not_a_missing_publisher():
    """Chrome's own error page (host 'chromewebdata') must read as site
    unreachable - telling the user to write a chromewebdata.py plugin is
    nonsense (live 2026-11-09, 10.1016/j.example.2024.130131)."""
    from lithub.connectors.cdp import CdpDownloader
    r = CdpDownloader._site_unreachable("chromewebdata", "ERR_TIMED_OUT")
    assert r["status"] == "site_unreachable"
    assert "ERR_TIMED_OUT" in r["reason"]
    assert "chromewebdata.py" not in r["reason"]
    assert CdpDownloader._site_unreachable("www.sciencedirect.com") is None
    assert CdpDownloader._site_unreachable("") is None


def test_iop_paywall_fails_fast_as_no_access():
    """IOP renders no pdf button and offers Purchase/Rent when the institutional IP
    is not entitled; that is no_access, not a selector bug (2026-11-09,
    #664/#671 sat out 30s and reported no_pdf_link)."""
    from lithub.connectors.cdp_publishers import iop

    class Page:
        def __init__(self, probe):
            self.probe = probe

        def evaluate(self, ws, js, timeout=30):
            return self.probe if "Purchase" in js else ""

    assert iop._paywalled(Page("paywall"), None) is True
    # a page WITH the pdf button never trips it (the probe returns 'has')
    assert iop._paywalled(Page("has"), None) is False
    # unknown/dead evaluation must not cost us a download opportunity
    assert iop._paywalled(Page(""), None) is False
    out = iop.run(Page("paywall"), None, {})
    assert out["status"] == "no_access", out
    assert "Purchase" in out["reason"]


class _IeeePage:
    """stampPDF delivers nothing (early-access item the institution is not
    licensed for); OpenAlex has an arXiv copy."""

    def __init__(self, oa_url="https://arxiv.org/pdf/0000.00000"):
        self.oa_url = oa_url
        self.fetched: list[str] = []
        self.nav: list[str] = []

    def _browser_call(self, *_a, **_k):
        return {}

    def send(self, *_a, **_k):
        return {}

    def evaluate(self, ws, js, timeout=30):
        return "10573947" if "document" in js else ""

    def navigate(self, ws, url, timeout=60):
        self.nav.append(url)

    def wait_new_pdf(self, pre, d, timeout, tick=None, tick_every=5.0):
        return None

    def http_fetch_pdf(self, url, download_dir):
        self.fetched.append(url)
        if url == self.oa_url:
            return Path("C:/fake/dl/0000.00000.pdf"), ""
        return None, "not-a-pdf"


def _ieee_ctx():
    return {"download_dir": "C:/fake/dl", "download_timeout": 480,
            "pre_existing": {}, "doi": "10.1109/ZZZZZ.2026.0000000",
            "report": lambda s: None}


def test_ieee_falls_back_to_the_openalex_oa_copy(monkeypatch):
    """stampPDF failed on #668 while arXiv had the paper; the plugin must
    fetch that instead of reporting a bare error."""
    from lithub.connectors import openalex
    from lithub.connectors.cdp_publishers import ieee
    monkeypatch.setattr(openalex, "get_by_doi",
                        lambda doi, mailto=None: {
                            "pdf_urls": ["https://arxiv.org/pdf/0000.00000"]})
    dl = _IeeePage()
    out = ieee.run(dl, None, _ieee_ctx())
    assert out["status"] == "downloaded", out
    assert out["via"].startswith("openalex-oa:")
    assert dl.fetched == ["https://arxiv.org/pdf/0000.00000"]


def test_ieee_without_any_oa_copy_stays_an_honest_error(monkeypatch):
    from lithub.connectors import openalex
    from lithub.connectors.cdp_publishers import ieee
    monkeypatch.setattr(openalex, "get_by_doi",
                        lambda doi, mailto=None: {"pdf_urls": ["https://x/y.pdf"]})
    out = ieee.run(_IeeePage(), None, _ieee_ctx())
    assert out["status"] == "error", out
    assert "no OA pdf" in out["reason"]


class _SdPage:
    """The live ScienceDirect shape (2026-11-09): the article page HAS
    li.ViewPDF (a token was minted), the delivery endpoint answers its own
    CPE00002 error page instead of a pdf."""

    ARTICLE = ("https://www.sciencedirect.com/science/article/pii/"
               "S0000000000000000")
    HREF = ("https://www.sciencedirect.com/science/article/pii/"
            "S0000000000000000/pdfft?md5=532452fd82048046d&pid=1-s2.0-main.pdf")

    def __init__(self, rejected=True, pdf=None, click=True):
        self.rejected, self.pdf, self.click_ok = rejected, pdf, click
        self.nav: list[str] = []
        self.headers: list[tuple] = []
        self.clicked = False

    def evaluate(self, ws, js, timeout=30):
        if "There was a problem providing the content" in js:
            return "rejected" if self.rejected else ""
        if "a.click()" in js:
            self.clicked = self.click_ok
            return "clicked" if self.click_ok else "none"
        if "querySelector" in js:
            return self.HREF + "\nli.ViewPDF a"
        if "location.origin" in js:
            return "https://www.sciencedirect.com"
        if "location.hostname" in js:
            return "pdf.sciencedirectassets.com"
        if "location.href" in js:
            return self.ARTICLE
        return ""

    def send(self, ws, method, params=None, timeout=60):
        self.headers.append((method, params))
        return {}

    def navigate(self, ws, url, timeout=60):
        self.nav.append(url)

    def wait_new_pdf(self, pre, d, timeout, tick=None, tick_every=5.0):
        return self.pdf if (self.pdf and self.clicked) else None

    def list_targets(self):
        return []


def _sd_ctx():
    return {"download_dir": "C:/fake/dl", "chrome_download_dir": "C:/fake/inc",
            "page_timeout": 60, "verify_timeout": 60, "download_timeout": 5,
            "pre_existing": {}, "doi": "10.1016/j.example.2024.130131",
            "report": lambda s: None}


def _sd_fast(monkeypatch, mod):
    monkeypatch.setattr(mod, "time", _NoSleepTime())
    monkeypatch.setattr(mod, "RENDER_WAIT", 1.0)
    monkeypatch.setattr(mod, "CLICK_WAIT", 0.5)
    monkeypatch.setattr(mod, "DOWNLOAD_WAIT", 0.5)
    monkeypatch.setattr(mod, "PROBE_SLICE", 0.1)


def test_sciencedirect_click_route_downloads(monkeypatch):
    from lithub.connectors.cdp_publishers import sciencedirect
    _sd_fast(monkeypatch, sciencedirect)
    dl = _SdPage(rejected=False, pdf=Path("C:/fake/dl/sd.pdf"))
    out = sciencedirect.run(dl, None, _sd_ctx())
    assert out["status"] == "downloaded", out
    assert out["via"].startswith("click:")
    # the anchor is clicked in-page, not navigated to from the browser bar
    assert dl.nav == []


def test_sciencedirect_delivery_rejection_is_fast_and_labelled(monkeypatch):
    """The old flow waited out 330s and said 'no new pdf appeared'. It must
    come back in seconds, clearly labelled as a delivery rejection."""
    from lithub.connectors.cdp_publishers import sciencedirect
    _sd_fast(monkeypatch, sciencedirect)
    dl = _SdPage(rejected=True)
    started = _real_time.time()
    out = sciencedirect.run(dl, None, _sd_ctx())
    assert out["status"] == "delivery_rejected", out
    assert "CPE00002" in out["reason"]
    assert _real_time.time() - started < 10
    # it re-minted the token off the article page and retried with a Referer
    assert dl.nav[0] == _SdPage.ARTICLE
    assert any(m == "Network.setExtraHTTPHeaders" and (p or {}).get("headers")
               for m, p in dl.headers)
    # ...and cleared the header again: the page target is reused
    assert dl.headers[-1] == ("Network.setExtraHTTPHeaders", {"headers": {}})


def test_sciencedirect_rejection_detector_reads_the_error_page():
    from lithub.connectors.cdp_publishers import sciencedirect

    class Page:
        def __init__(self, txt):
            self.txt = txt

        def evaluate(self, ws, js, timeout=30):
            return "rejected" if self.txt else ""

    assert sciencedirect._delivery_rejected(Page("CPE00002"), None) is True
    assert sciencedirect._delivery_rejected(Page(""), None) is False


# ---- wrong-document guard (live 2026-11-09: three Elsevier records) --------

def test_text_matches_document_accepts_the_right_paper():
    from lithub.connectors.cdp import CdpDownloader as D
    t = ("Example Journal 63 (2014) 674-680 http://dx.doi.org/10.1016/"
         "j.example.2013.10.023 A new mathematical programming approach to "
         "optimize delivery route plans")
    assert D._text_matches_document(
        t, "10.1016/j.example.2013.10.023",
        "A new mathematical programming approach to optimize delivery route plans")


def test_text_matches_document_rejects_a_recommended_article():
    """The live failure: an unavailable 1996 DOI's page recommended another
    paper and the strategy downloaded THAT pdf. Its text carries neither the
    DOI nor the title."""
    from lithub.connectors.cdp import CdpDownloader as D
    paper = ("Effects of supply variability on the inventory and costs "
             "of a 3-stage supply chain. Journal of Operations Planning & "
             "Logistics 214 (2021) 104674 "
             "doi:10.1016/j.example.2021.104674")
    assert not D._text_matches_document(
        paper, "10.1016/0000-0000(95)00009-7",
        "Scheduling effects on queueing delay")


def test_text_matches_document_never_blocks_what_it_cannot_judge():
    """A scanned paper has no text layer and a Chinese title has no latin
    tokens - neither may be called a wrong document."""
    from lithub.connectors.cdp import CdpDownloader as D
    assert D._text_matches_document("", "10.1016/x.y", "Some English Title")
    assert D._text_matches_document(
        "扫描件没有文字层", "10.1016/x.y", "中文明清两代的治河方略研究")


def test_pdf_matches_document_reads_the_file(tmp_path):
    """End to end over a real pdf: the DOI decides it."""
    pymupdf = pytest.importorskip("pymupdf")
    from lithub.connectors.cdp import CdpDownloader as D

    def make(name: str, text: str) -> Path:
        doc = pymupdf.open()
        page = doc.new_page()
        # insert_text does not wrap: a long string runs off the page and the
        # text layer keeps only the first words (which made the "bad" case
        # unjudgeable instead of wrong)
        page.insert_textbox(pymupdf.Rect(50, 50, 545, 780), text)
        p = tmp_path / name
        doc.save(str(p))
        doc.close()
        return p

    # a real delivered pdf has a full text layer (thousands of words); a
    # 12-word stub is "cannot judge" territory, not a wrong-paper verdict
    filler = (" the measurement was carried out in a climate chamber with a "
              "sensor array and the results are compared against the "
              "numerical model for several inflow conditions ") * 12
    good = make("good.pdf", "doi:10.1016/j.example.2019.115064 moving sources"
                            + filler)
    bad = make("bad.pdf", "Example Engineering 202 (2020) 107108 hydrofoil"
                          + filler)
    dl = object.__new__(D)
    assert dl._pdf_matches_document(good, "10.1016/j.example.2019.115064",
                                    "Localization of sources with a sensor array")
    assert not dl._pdf_matches_document(bad, "10.1016/0000-0000(96)00024-9",
                                        "Some effects of batching")


def test_sciencedirect_gone_article_never_uses_a_recommendation():
    """Live 2026-11-09: three 1990s DOIs land on a "sorry, not available" page
    whose pmc carousel carries pdfft links; clicking one downloaded another
    paper. The page must be recognised before any link is taken."""
    from lithub.connectors.cdp_publishers import sciencedirect

    class Page:
        def __init__(self, gone):
            self.gone = gone
            self.clicked = 0

        def evaluate(self, ws, js, timeout=30):
            if "couldn't" in js or "could not" in js:
                return "missing" if self.gone else ""
            if "a.click()" in js:
                self.clicked += 1
                return "clicked"
            if "querySelector" in js:
                return _SdPage.HREF + "\nli.ViewPDF a"
            if "location.href" in js:
                return _SdPage.ARTICLE
            return ""

        def send(self, *a, **k):
            return {}

        def navigate(self, *a, **k):
            return None

        def wait_new_pdf(self, *a, **k):
            return None

    gone = Page(True)
    out = sciencedirect.run(gone, None, _sd_ctx())
    assert out["status"] == "no_pdf_link", out
    assert "推荐" in out["reason"]
    assert gone.clicked == 0, "no pdf link may be used on a gone-article page"
