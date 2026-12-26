"""收进来的 Sci-Hub 下载器(lithub/connectors/literature_downloader):原模块的行为原样保留,
新加的可选规则只在用户打开对应开关时才生效。

全部不联网:``session.get`` 换成按 URL 应答的假函数。改 ``scihub_downloader.py`` 的
镜像循环前先看这里。

默认(= 用户独立模块的行为,一个参数都不传):
- 直连也把每轮的全部镜像试一遍,共 max_retries 轮;
- 镜像答「article not found」照旧继续问其余镜像;
- 不冷却;连接超时与读超时相同。

用户在页面「设置」里打开之后才生效的可选规则(2026-12-07 新加,默认都关):
- ``direct_single_round``  直连只试一轮(有代理可换时仍然是 max_retries 轮);
- ``stop_on_not_found``    镜像答「没有这篇」就停,不再问其余镜像;
- ``mirror_cooldown``      连不上的镜像连续两次失败后冷却;答过话就清零;
- ``connect_timeout``      连接超时比读超时短;
- ``mirrors``              换一份镜像列表。
两条恒定的规则:404 既不算「没有这篇」也不算「连不上」;失败原因写明最后卡在哪个镜像。
"""
import pytest
import requests
from pathlib import Path

from lithub.connectors.literature_downloader import (MirrorUnreachable,
                                                     ProxyManager,
                                                     SciHubDownloader,
                                                     SciHubNotFound)

PDF = b"%PDF-1.4\n" + b"%" * 400
NOT_FOUND_EN = b"<html><title>Sci-Hub</title><p>ARTICLE NOT FOUND</p></html>"
NOT_FOUND_RU = ("<html><p>Статья не найдена в базе.</p></html>"
                ).encode("windows-1251")
CHALLENGE = b"<html><p>Please solve the puzzle to continue</p></html>"
ARTICLE = (b'<html><embed src="//x.storage/paper.pdf" type="application/pdf"/>'
           b"</html>")
PDF_URL = "https://x.storage/paper.pdf"


class _Resp:
    def __init__(self, status=200, content=b""):
        self.status_code = status
        self.content = content
        self.headers = {}

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    def iter_content(self, chunk_size=None):
        yield self.content


def _downloader(tmp_path, answers, mirrors, proxies=None, **options):
    """A downloader whose session.get answers from `answers` (url -> _Resp or
    Exception, or a list consumed one call at a time). Returns (downloader, calls,
    timeouts). `options` are the optional constructor switches - all off by default."""
    d = SciHubDownloader(
        proxy_manager=ProxyManager(default_proxies=proxies),
        output_dir=str(tmp_path), **options)
    d._mirror_order = list(mirrors)
    calls, timeouts = [], []

    def fake_get(url, **kw):
        calls.append(url)
        timeouts.append(kw.get("timeout"))
        a = answers[url]
        if isinstance(a, list):
            a = a.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a

    d.session.get = fake_get
    d.proxy_manager.select_best_proxy = lambda *a, **k: None   # 不探测代理
    return d, calls, timeouts


def _download(d, doi="10.9999/x", max_retries=3):
    """One download() call into the downloader's own directory."""
    return d.download(doi, output_dir=str(d.output_dir), filename="paper.pdf",
                      max_retries=max_retries)


# ------------------------------------------------ 默认 = 原模块的行为

def test_by_default_every_mirror_is_tried_in_every_round(tmp_path):
    """原模块:重试轮数的本意是「换个代理再试」,直连时也照样把全部镜像试满。"""
    a, b = "https://a.test", "https://b.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, CHALLENGE),
        f"{b}/10.9999/x": requests.exceptions.ConnectTimeout("t"),
    }, [a, b])
    r = _download(d)
    assert r.success is False
    assert "所有 SciHub 镜像都无法下载（已重试 3 次）" in r.error     # 原模块的失败原因
    assert b in r.error                                              # 附:最后卡在哪
    assert calls == [f"{a}/10.9999/x", f"{b}/10.9999/x"] * 3
    assert not list(tmp_path.iterdir())                              # 残留已清
    assert d._cooldown == {} and d._streak == {}                     # 没开冷却:什么都不记


def test_direct_single_round_is_an_option(tmp_path):
    a, b = "https://a.test", "https://b.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, CHALLENGE),
        f"{b}/10.9999/x": requests.exceptions.ConnectTimeout("t"),
    }, [a, b], direct_single_round=True)
    r = _download(d)                             # max_retries=3
    assert r.success is False
    assert "已重试 1 次" in r.error and b in r.error
    assert len(calls) == 2                       # 直连没有代理可换:只试一轮


def test_verification_is_reported_without_following_an_ad_and_resets(tmp_path):
    host = "https://mirror.test"
    page = b'<title>Verification - Sci-Hub</title><iframe src="https://ads.invalid/start"></iframe>'
    url = host + "/10.9999/x"
    d, calls, _ = _downloader(tmp_path, {url: [_Resp(200, page), _Resp(200, PDF)]}, [host])
    result = _download(d, max_retries=1)
    assert not result.success and "人机验证" in result.error
    assert calls == [url] and d.verification_hosts == {"mirror.test"}
    assert _download(d, max_retries=1).success
    assert not d.verification_hosts


def test_by_default_a_not_found_page_does_not_stop_the_other_mirrors(tmp_path):
    """原模块:镜像说「没有」照旧问下一个——别的镜像可能「有」。"""
    a, b = "https://a.test", "https://b.test"
    for page in (NOT_FOUND_EN, NOT_FOUND_RU):
        d, calls, _ = _downloader(tmp_path, {
            f"{a}/10.9999/x": _Resp(200, page),
            f"{b}/10.9999/x": _Resp(200, ARTICLE),
            PDF_URL: _Resp(200, PDF),
        }, [a, b])
        r = _download(d, max_retries=1)
        assert r.success is True and r.source == "scihub"
        assert calls == [f"{a}/10.9999/x", f"{b}/10.9999/x", PDF_URL]
        (tmp_path / "paper.pdf").unlink()         # 下一轮不能被当成缓存命中


def test_by_default_the_not_found_page_is_just_a_failed_mirror(tmp_path):
    a = "https://a.test"
    d, _, _ = _downloader(tmp_path, {f"{a}/10.9999/x": _Resp(200, NOT_FOUND_EN)}, [a])
    r = _download(d, max_retries=1)
    assert r.success is False
    assert "无法从页面提取 PDF 链接" in r.error            # 原模块的原因,不改写
    assert "没有这篇" not in r.error


def test_stop_on_not_found_is_an_option(tmp_path):
    a, b = "https://a.test", "https://b.test"
    for page in (NOT_FOUND_EN, NOT_FOUND_RU):
        d, calls, _ = _downloader(tmp_path, {
            f"{a}/10.9999/x": _Resp(200, page),
            f"{b}/10.9999/x": _Resp(200, ARTICLE),        # 别的镜像本来「有」
            PDF_URL: _Resp(200, PDF),
        }, [a, b], stop_on_not_found=True)
        r = _download(d, max_retries=1)
        assert r.success is False and "库里没有这篇" in r.error
        assert calls == [f"{a}/10.9999/x"]                # 不再问其余镜像


def test_the_not_found_wording_cannot_break_a_page_that_has_a_pdf(tmp_path):
    """The marker is only consulted when no PDF link was found on the page."""
    page = b"<html>article not found<article><embed src='//x.storage/paper.pdf'/></html>"
    d, _, _ = _downloader(tmp_path, {
        "https://a.test/10.9999/x": _Resp(200, page),
        PDF_URL: _Resp(200, PDF),
    }, ["https://a.test"], stop_on_not_found=True)
    r = _download(d, max_retries=1)
    assert r.success is True and r.source == "scihub"


def test_by_default_the_connect_timeout_equals_the_read_timeout(tmp_path):
    a = "https://a.test"
    d, _, timeouts = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, ARTICLE),
        PDF_URL: _Resp(200, PDF),
    }, [a])
    _download(d, max_retries=1)
    assert timeouts == [60, 60] and d.connect_timeout is None   # 原模块:只有一个 timeout


def test_connect_timeout_is_an_option(tmp_path):
    a = "https://a.test"
    d, _, timeouts = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, ARTICLE),
        PDF_URL: _Resp(200, PDF),
    }, [a], connect_timeout=10)
    _download(d, max_retries=1)
    assert timeouts == [(10, 60), (10, 60)]      # 连不上 10 秒就放弃;读留 60 秒
    d.timeout = 5
    assert d._request_timeout() == (5, 5)        # 用户设得更短时不反向放宽


def test_a_custom_mirror_list_is_an_option(tmp_path):
    only = "https://only.test"
    d = SciHubDownloader(proxy_manager=ProxyManager(), output_dir=str(tmp_path),
                         mirrors=[only])
    assert d._mirror_order == [only]
    plain = SciHubDownloader(proxy_manager=ProxyManager(), output_dir=str(tmp_path))
    assert plain._mirror_order == list(SciHubDownloader.SCIHUB_MIRRORS)   # 不传 = 模块内置
    # 下载成功的镜像置顶(原模块的行为),换了列表也一样
    d._promote_mirror(only)
    assert d._mirror_order == [only]


def test_404_is_neither_not_found_nor_unreachable(tmp_path):
    a, b = "https://a.test", "https://b.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(404),
        f"{b}/10.9999/x": _Resp(200, ARTICLE),
        PDF_URL: _Resp(200, PDF),
    }, [a, b], mirror_cooldown=True, stop_on_not_found=True)
    r = _download(d, max_retries=1)
    assert r.success is True                     # 下一个镜像照常接手
    assert calls[0].startswith(a) and calls[1].startswith(b)
    assert d._streak[a] == 0 and a not in d._cooldown


def test_by_default_nothing_is_ever_cooled_down(tmp_path):
    dead = "https://dead.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{dead}/10.9999/x": requests.exceptions.ConnectionError("refused"),
    }, [dead])
    for _ in range(4):                           # 连败 12 次:原模块照样每次都试
        _download(d)
    assert len(calls) == 12 and d._cooldown == {}


# ------------------------------------------------ 冷却(开关打开才生效)

def test_an_unreachable_mirror_cools_down_and_is_skipped_later(tmp_path):
    dead, alive = "https://dead.test", "https://alive.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{dead}/10.9999/x": requests.exceptions.ConnectionError("refused"),
        f"{alive}/10.9999/x": _Resp(200, NOT_FOUND_EN),
    }, [dead, alive], mirror_cooldown=True, direct_single_round=True)
    assert _download(d).success is False
    assert _download(d).success is False
    assert calls == [f"{dead}/10.9999/x", f"{alive}/10.9999/x"] * 2   # 连败两次才冷却
    assert dead in d._cooldown
    assert _download(d).success is False
    assert calls[-1] == f"{alive}/10.9999/x" and len(calls) == 5      # 第三篇不再等它


def test_when_every_mirror_is_cooling_down_it_fails_fast_and_says_so(tmp_path):
    a, b = "https://a.test", "https://b.test"
    d, calls, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": requests.exceptions.ConnectTimeout("t"),
        f"{b}/10.9999/x": _Resp(503),
    }, [a, b], mirror_cooldown=True, direct_single_round=True)
    _download(d)
    _download(d)                                # 两个镜像各连败两次 → 都在冷却
    r = _download(d)
    assert r.success is False and "暂停尝试" in r.error and "分钟" in r.error
    assert len(calls) == 4                      # 这一篇一个请求都没发


def test_a_mirror_that_answers_is_never_cooled_down(tmp_path):
    a = "https://a.test"
    d, _, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": [
            requests.exceptions.ConnectTimeout("t"),   # 连败 1
            _Resp(200, CHALLENGE),                      # 答话了:清零
            requests.exceptions.ConnectTimeout("t"),   # 又连败 1,不到 2
        ],
    }, [a], mirror_cooldown=True, direct_single_round=True)
    for _ in range(3):
        _download(d)
    assert a not in d._cooldown and d._streak[a] == 1


@pytest.mark.parametrize("status", [403, 429, 500, 502, 503])
def test_waf_and_server_errors_count_as_unreachable(tmp_path, status):
    a = "https://a.test"
    d, _, _ = _downloader(tmp_path, {f"{a}/10.9999/x": _Resp(status)}, [a],
                          mirror_cooldown=True, direct_single_round=True)
    _download(d)
    _download(d)
    assert a in d._cooldown


def test_success_promotes_the_mirror_and_clears_its_streak(tmp_path):
    a, b = "https://a.test", "https://b.test"
    d, _, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, ARTICLE),
        PDF_URL: _Resp(200, PDF),
    }, [a, b], mirror_cooldown=True)
    d._streak[a] = 1
    r = _download(d, max_retries=1)
    assert r.success is True and Path(r.pdf_path).read_bytes() == PDF
    assert d._mirror_order[0] == a and d._streak[a] == 0


def test_with_proxies_configured_the_retry_rounds_are_kept(tmp_path):
    """direct_single_round only short-circuits when there is no proxy to switch to."""
    a = "https://a.test"
    proxies = [{"name": "p", "host": "127.0.0.1", "port": 7890}]
    d, calls, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": requests.exceptions.ConnectionError("x"),
    }, [a], proxies=proxies, direct_single_round=True, mirror_cooldown=True)
    _download(d)                                # max_retries=3
    assert len(calls) == 3                      # 有代理可换:每轮换一次再试
    assert d._streak[a] == 1 and a not in d._cooldown   # 同一篇的重试轮只算一次连败


def test_connection_errors_are_classified_only_while_cooldown_is_on(tmp_path):
    """MirrorUnreachable is an internal signal of the cooldown switch: with the
    switch off the module's original exception propagates unchanged."""
    a = "https://a.test"
    d, _, _ = _downloader(tmp_path, {f"{a}/10.9999/x": requests.exceptions.ConnectTimeout("t")}, [a])
    with pytest.raises(requests.exceptions.ConnectTimeout):
        d._download_from_mirror("10.9999/x", a, Path(tmp_path) / "p.pdf")
    d, _, _ = _downloader(tmp_path, {f"{a}/10.9999/x": requests.exceptions.ConnectTimeout("t")},
                          [a], mirror_cooldown=True)
    with pytest.raises(MirrorUnreachable):
        d._download_from_mirror("10.9999/x", a, Path(tmp_path) / "p.pdf")
    d, _, _ = _downloader(tmp_path, {f"{a}/10.9999/x": _Resp(200, NOT_FOUND_EN)},
                          [a], stop_on_not_found=True)
    with pytest.raises(SciHubNotFound):
        d._download_from_mirror("10.9999/x", a, Path(tmp_path) / "p.pdf")


# ------------------------------------------------ 缓存命中(原模块加固,原样保留)

def test_a_stale_file_from_an_earlier_attempt_is_not_a_cache_hit(tmp_path):
    """A leftover that is not a PDF is deleted and the download proceeds (the
    chain additionally deletes the target before every call)."""
    a = "https://a.test"
    d, _, _ = _downloader(tmp_path, {
        f"{a}/10.9999/x": _Resp(200, ARTICLE),
        PDF_URL: _Resp(200, PDF),
    }, [a])
    (tmp_path / "paper.pdf").write_bytes(b"<html>blocked</html>")
    r = _download(d, max_retries=1)
    assert r.success is True and r.source == "scihub"    # 不是 "cache"


def test_a_complete_leftover_is_a_cache_hit_and_never_refetched(tmp_path):
    """Why the chain must clear the target itself: the downloader happily
    returns a leftover that starts with %PDF without asking any mirror."""
    a = "https://a.test"
    d, calls, _ = _downloader(tmp_path, {}, [a])
    (tmp_path / "paper.pdf").write_bytes(PDF)
    r = _download(d, max_retries=1)
    assert r.success is True and r.source == "cache" and calls == []


def test_download_without_any_directory_says_so(tmp_path):
    """output_dir=None (the chain's choice, so that no pdfs/all appears in the
    process working directory): download() must be told where to save."""
    d, _, _ = _downloader(tmp_path, {}, ["https://a.test"])
    d.output_dir = None
    with pytest.raises(ValueError):
        d.download("10.9999/x")
