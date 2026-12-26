"""literature_downloader(用户自己的模块,收在 lithub/connectors/ 下)的功能逐个有测试守着。

背景(用户 2026-12-07):这个模块第一次被收进来时,自动 VPN、环境代理、若干函数与参数
被以「不推荐」为由去掉或默认关掉了——那不是程序该做的决定。现在模块原样恢复,这里
把恢复回来的东西逐个测住,谁以后再想删,先过这一关:

- 包的导出与原版一致;``multi_source_downloader.py`` 与原版逐字节相同;
- ``ProxyManager.from_yaml`` / ``create_default_proxy_manager`` / 智能选择;
- ``UnpaywallClient.download_pdf`` / ``download_by_doi`` / ``get_oa_rate``、环境变量邮箱;
- ``VPNDetector``:检测顺序、读 Mihomo 端口、系统代理、常见端口、启动 Mihomo(假进程);
- ``SciHubDownloader()`` 不传参数就是原模块的默认行为:自动检测并启动 VPN;
- ``MultiSourceDownloader`` 与命令行 ``scripts/downloader_cli.py``。

全部不联网、不启动任何进程:requests / socket / subprocess / psutil 都换成假对象。
tests/conftest.py 里有一道全局护栏(探测一律未命中、启动一律报错);这里要测真实逻辑
的用例用 ``REAL_*`` 把原方法临时换回来,再在更低一层放假对象。
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
import requests

from lithub.connectors import literature_downloader as ld
from lithub.connectors.literature_downloader import (DownloadResult,
                                                     MultiSourceDownloader,
                                                     MultiSourceResult,
                                                     ProxyInfo,
                                                     ProxyManager,
                                                     SciHubDownloader,
                                                     UnpaywallClient,
                                                     UnpaywallLocation,
                                                     UnpaywallResult,
                                                     VPNDetector,
                                                     create_default_proxy_manager,
                                                     create_multi_source_downloader,
                                                     create_unpaywall_client,
                                                     proxy_manager as pm_mod,
                                                     scihub_downloader as sd,
                                                     vpn_detector as vd)

ROOT = Path(__file__).resolve().parents[1]
# 原独立模块不在仓库里;需要对照时用环境变量指向本机那份(避免把个人绝对路径写进仓库)
_ORIGINAL_DIR = os.environ.get("LITHUB_ORIGINAL_DOWNLOADER")
ORIGINAL = Path(_ORIGINAL_DIR) if _ORIGINAL_DIR else None

#: conftest 的全局护栏会把这两个方法换掉;这里要在更低一层测真实逻辑,先把原方法留住
REAL_TEST_PROXY = VPNDetector._test_proxy
REAL_START_MIHOMO = VPNDetector.start_mihomo

PDF = b"%PDF-1.4\n" + b"%" * 300


class _Resp:
    def __init__(self, status=200, content=b"", headers=None):
        self.status_code = status
        self.content = content
        self.headers = headers or {}

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content)


def _throws(exc):
    def fake(*a, **k):
        raise exc
    return fake


def _oa(doi="10.1/x", pdf=None, landing=None, is_oa=True):
    return UnpaywallResult(doi=doi, is_oa=is_oa, oa_locations=[], best_oa_location=(
        UnpaywallLocation(url=landing or "https://repo.example/landing", source="repo",
                          url_for_pdf=pdf, is_oa=is_oa)))


# ------------------------------------------------ 包本身

def test_the_package_exports_everything_the_standalone_module_did():
    for name in ("MultiSourceDownloader", "MultiSourceResult", "DownloadSource",
                 "create_multi_source_downloader", "UnpaywallClient", "UnpaywallResult",
                 "UnpaywallLocation", "create_unpaywall_client", "SciHubDownloader",
                 "DownloadResult", "ProxyManager", "ProxyInfo",
                 "create_default_proxy_manager", "VPNDetector", "VPNProxyInfo",
                 "__version__"):
        assert hasattr(ld, name), name
    assert set(ld.__all__) <= set(vars(ld))
    assert ld.__version__ == "1.0.0"


@pytest.mark.skipif(ORIGINAL is None or not ORIGINAL.is_dir(),
                    reason="原模块文件夹不在这台机器上(可用 LITHUB_ORIGINAL_DOWNLOADER 指定)")
def test_the_vendored_module_matches_the_standalone_one(monkeypatch):
    """恢复的凭据:逐个对照原文件夹(只读——导入时不写字节码,不在里面留任何东西)。
    multi_source_downloader.py 必须逐字节相同;其余文件里原版的每一个成员都必须还在,
    原版参数一个不少、默认值不变。"""
    import inspect
    orig_dir = ORIGINAL / "literature_downloader"
    here = Path(ld.__file__).parent
    assert (orig_dir / "multi_source_downloader.py").read_bytes() == \
           (here / "multi_source_downloader.py").read_bytes()

    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(ORIGINAL))
    import literature_downloader as orig                  # 原文件夹里的那一份
    for cls in ("UnpaywallClient", "SciHubDownloader", "ProxyManager",
                "VPNDetector", "MultiSourceDownloader"):
        for name in vars(getattr(orig, cls)):
            if not name.startswith("__"):
                assert hasattr(getattr(ld, cls), name), f"{cls}.{name} 没了"
    for mod, cls, fn in (("unpaywall_client", "UnpaywallClient", "__init__"),
                         ("unpaywall_client", "UnpaywallClient", "download_pdf"),
                         ("unpaywall_client", "UnpaywallClient", "download_by_doi"),
                         ("unpaywall_client", "UnpaywallClient", "get_oa_rate"),
                         ("unpaywall_client", None, "create_unpaywall_client"),
                         ("scihub_downloader", "SciHubDownloader", "__init__"),
                         ("scihub_downloader", "SciHubDownloader", "download"),
                         ("scihub_downloader", "SciHubDownloader", "download_batch"),
                         ("scihub_downloader", "SciHubDownloader", "check_mirrors"),
                         ("proxy_manager", "ProxyManager", "__init__"),
                         ("proxy_manager", "ProxyManager", "from_yaml"),
                         ("proxy_manager", None, "create_default_proxy_manager"),
                         ("vpn_detector", "VPNDetector", "__init__"),
                         ("vpn_detector", "VPNDetector", "start_mihomo"),
                         ("vpn_detector", "VPNDetector", "ensure_proxy_running"),
                         ("multi_source_downloader", "MultiSourceDownloader", "download"),
                         ("multi_source_downloader", "MultiSourceDownloader", "download_batch"),
                         ("multi_source_downloader", None, "create_multi_source_downloader")):
        old_mod, new_mod = getattr(orig, mod), getattr(ld, mod)
        old = inspect.signature(getattr(getattr(old_mod, cls), fn) if cls
                                else getattr(old_mod, fn))
        new = inspect.signature(getattr(getattr(new_mod, cls), fn) if cls
                                else getattr(new_mod, fn))
        for name, p in old.parameters.items():
            assert name in new.parameters, f"{mod}.{cls or ''}.{fn}: 参数 {name} 没了"
            assert new.parameters[name].default == p.default, \
                f"{mod}.{cls or ''}.{fn}: 参数 {name} 的默认值变了"
    assert SciHubDownloader.SCIHUB_MIRRORS == orig.SciHubDownloader.SCIHUB_MIRRORS
    assert SciHubDownloader.BROWSER_HEADERS == orig.SciHubDownloader.BROWSER_HEADERS
    assert VPNDetector.VPN_CONFIGS == orig.VPNDetector.VPN_CONFIGS
    assert VPNDetector.TEST_URLS == orig.VPNDetector.TEST_URLS


# ------------------------------------------------ ProxyManager

def test_create_default_proxy_manager_is_the_module_default():
    pm = create_default_proxy_manager()
    assert [(p.name, p.host, p.port) for p in pm.proxies] == [("Mihomo", "127.0.0.1", 7890)]
    pm = create_default_proxy_manager(host="10.0.0.2", port=7899, name="办公室")
    assert [(p.name, p.host, p.port) for p in pm.proxies] == [("办公室", "10.0.0.2", 7899)]


def test_from_yaml_loads_the_proxy_list(tmp_path):
    yml = tmp_path / "proxies.yaml"
    yml.write_text("proxies:\n"
                   "  - name: a\n    server: 1.2.3.4\n    port: 1111\n    type: socks5\n"
                   "  - name: broken\n    server: no-port\n"
                   "  - just a string\n", encoding="utf-8")
    pm = ProxyManager.from_yaml(str(yml))
    assert [(p.name, p.host, p.port, p.proxy_type) for p in pm.proxies] == [
        ("a", "1.2.3.4", 1111, "socks5")]
    assert pm.max_concurrent == 10 and pm.test_timeout == 5.0
    assert ProxyManager.from_yaml(str(tmp_path / "nope.yaml")).proxies == []   # 文件不存在
    (tmp_path / "list.yaml").write_text("- 1\n- 2\n", encoding="utf-8")
    assert ProxyManager.from_yaml(str(tmp_path / "list.yaml")).proxies == []   # 不是映射


def test_from_yaml_without_pyyaml_says_so(tmp_path, monkeypatch, caplog):
    yml = tmp_path / "p.yaml"
    yml.write_text("proxies: []\n", encoding="utf-8")
    monkeypatch.setattr(pm_mod, "yaml", None)
    assert ProxyManager.from_yaml(str(yml)).proxies == []
    assert "PyYAML" in caplog.text


def test_select_best_proxy_picks_the_fastest_reachable_one(monkeypatch):
    pm = ProxyManager(default_proxies=[{"name": "slow", "host": "h", "port": 1},
                                       {"name": "fast", "host": "h", "port": 2},
                                       {"name": "dead", "host": "h", "port": 3}])
    latency = {"slow": (900.0, True), "fast": (80.0, True), "dead": (9999.0, False)}

    def probe(p):
        p.latency = latency[p.name][0]
        return latency[p.name]                      # (延迟毫秒, 是否成功)
    monkeypatch.setattr(pm, "test_proxy_latency", probe)
    best = pm.select_best_proxy()
    assert best.name == "fast" and best.proxy_url == "http://h:2"
    assert ProxyManager().select_best_proxy() is None          # 没有代理:不探测
    assert pm.select_best_proxy(max_concurrent=1).name == "slow"   # 只测前 N 个


def test_stats_and_trust_env():
    pm = create_default_proxy_manager()
    p = pm.proxies[0]
    pm.record_failure(p)
    pm.record_success(p)
    pm.record_success(p)
    assert p.success_rate == pytest.approx(200 / 3) and pm.get_best_by_stats() is p
    assert pm.get_stats()[0]["name"] == "Mihomo"
    pm.record_success(None)                                   # 直连模式:安全跳过
    pm.record_failure(None)
    assert pm.trust_env is None                                # 默认:不动 requests 的设置
    assert ProxyManager(trust_env=False).trust_env is False
    assert ProxyInfo("a", "h", 1).to_dict()["success_rate"] == 0.0


def test_latency_test_honours_the_trust_env_switch(monkeypatch):
    seen, connected = [], []

    class _Sock:
        def settimeout(self, t):
            pass

        def connect(self, addr):
            connected.append(addr)

        def close(self):
            pass

    class _Sess:
        trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url, **kw):
            seen.append(("session", self.trust_env))
            return _Resp(200)

    monkeypatch.setattr(pm_mod.socket, "socket",
                        lambda *a: (_ for _ in ()).throw(ConnectionError("closed")))
    monkeypatch.setattr(requests, "Session", _Sess)
    monkeypatch.setattr(requests, "get", lambda url, **kw: seen.append(("plain", None)) or _Resp(200))
    monkeypatch.setattr(ProxyManager, "TEST_URLS", ["https://t.example"])
    # TCP 都连不上:不算成功(全程没有真的去连任何端口)
    assert ProxyManager().test_proxy_latency(ProxyInfo("a", "127.0.0.1", 7890)) == (9999.0, False)
    assert seen == []

    monkeypatch.setattr(pm_mod.socket, "socket", lambda *a: _Sock())
    out = [ProxyManager().test_proxy_latency(ProxyInfo("a", "127.0.0.1", 7890)),
           ProxyManager(trust_env=False).test_proxy_latency(ProxyInfo("a", "127.0.0.1", 7890)),
           ProxyManager(trust_env=True).test_proxy_latency(ProxyInfo("a", "127.0.0.1", 7890))]
    assert all(ok and lat >= 0 for lat, ok in out)
    assert seen == [("plain", None), ("session", False), ("session", True)]
    assert connected == [("127.0.0.1", 7890)] * 3


# ------------------------------------------------ UnpaywallClient

def test_unpaywall_client_validates_the_email():
    for bad in ("", "not-an-email", "someone@example.com"):
        with pytest.raises(ValueError):
            UnpaywallClient(bad)                       # Unpaywall 一律拒绝占位邮箱
    assert UnpaywallClient("someone@university.edu").email == "someone@university.edu"


def test_create_unpaywall_client_reads_the_environment_variable(monkeypatch):
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
    with pytest.raises(ValueError) as e:
        create_unpaywall_client()
    assert "UNPAYWALL_EMAIL" in str(e.value)
    monkeypatch.setenv("UNPAYWALL_EMAIL", "  env@university.edu \n")
    assert create_unpaywall_client().email == "env@university.edu"
    assert create_unpaywall_client("arg@university.edu").email == "arg@university.edu"


def test_unpaywall_query_parses_locations_and_survives_misses(monkeypatch):
    c = UnpaywallClient("someone@university.edu")
    asked = []
    payload = {"doi": "10.1/x", "is_oa": True, "title": "T", "year": 2020,
               "journal_name": "J", "best_oa_location": {"url": "https://r/l",
                                                        "url_for_pdf": "https://r/p.pdf",
                                                        "source": "repo"},
               "oa_locations": [{"url": "https://r/other", "url_for_pdf": None}]}
    answer = [_Resp(200, json.dumps(payload).encode())]

    def get(url, params=None, timeout=None):
        asked.append((url, params))
        return answer[0]
    monkeypatch.setattr(c.session, "get", get)
    r = c.query("10.1/x")
    assert asked == [(f"{c.API_BASE}/10.1/x", {"email": c.email})]
    assert r.has_pdf and r.pdf_url == "https://r/p.pdf"       # 直链优先
    assert (r.title, r.year, r.journal) == ("T", "2020", "J")
    assert r.oa_locations[0].url == "https://r/other"
    assert c.USER_AGENT.startswith("LiteratureHub-Downloader")
    for miss in (_Resp(404), _Resp(422), _Resp(500)):
        answer[0] = miss
        assert c.query("10.1/x") is None             # 404 / 422 / 其它:都是 None,不抛
    monkeypatch.setattr(c.session, "get", _throws(requests.exceptions.Timeout()))
    assert c.query("10.1/x") is None
    monkeypatch.setattr(c.session, "get", _throws(RuntimeError("boom")))
    assert c.query("10.1/x") is None
    # 兜底:best 位置没有直链时,在其余位置里找第一个直链
    assert UnpaywallResult("d", True, [UnpaywallLocation(url="u", source="s",
                                                         url_for_pdf="p.pdf")],
                           None).pdf_url == "p.pdf"
    assert UnpaywallResult("d", False, [], None).has_pdf is False


def test_download_pdf_only_accepts_real_pdfs(monkeypatch):
    c = UnpaywallClient("someone@university.edu")
    monkeypatch.setattr(c.session, "get", lambda url, **kw: _Resp(200, PDF[:50] + b"tail"))
    assert c.download_pdf("https://r/p.pdf", timeout=5) == PDF[:50] + b"tail"
    monkeypatch.setattr(c.session, "get", lambda url, **kw: _Resp(200, b"<html>landing</html>"))
    assert c.download_pdf("https://r/l") is None       # 落地页:不是 PDF
    monkeypatch.setattr(c.session, "get", lambda url, **kw: _Resp(403))
    assert c.download_pdf("https://r/p.pdf") is None
    noisy = b"junk" * 100 + PDF                       # %PDF 不一定在第一个字节:前 1KB 内算
    monkeypatch.setattr(c.session, "get", lambda url, **kw: _Resp(200, noisy))
    assert c.download_pdf("https://r/p.pdf") == noisy
    monkeypatch.setattr(c.session, "get", _throws(requests.exceptions.Timeout()))
    assert c.download_pdf("https://r/p.pdf") is None


def test_download_by_doi_writes_the_file(tmp_path, monkeypatch):
    c = UnpaywallClient("someone@university.edu")
    out = tmp_path / "deep" / "paper.pdf"
    monkeypatch.setattr(c, "download_pdf", lambda url, timeout=60: PDF)
    monkeypatch.setattr(c, "query", lambda doi: _oa())
    assert c.download_by_doi("10.1/x", str(out)) is True
    assert out.read_bytes() == PDF
    monkeypatch.setattr(c, "query", lambda doi: UnpaywallResult(doi, False, [], None))
    assert c.download_by_doi("10.1/x", str(out)) is False     # 没有开放获取版本
    monkeypatch.setattr(c, "query", lambda doi: _oa())
    monkeypatch.setattr(c, "download_pdf", lambda url, timeout=60: None)
    assert c.download_by_doi("10.1/x", str(out)) is False     # 有,但没下到


def test_get_oa_rate_and_candidate_urls(monkeypatch):
    c = UnpaywallClient("someone@university.edu")
    monkeypatch.setattr(c, "query", lambda doi: _oa(doi) if doi != "nope" else None)
    assert c.get_oa_rate(["a", "nope", "b"]) == {
        "total": 3, "oa_count": 2, "oa_rate": pytest.approx(200 / 3)}
    assert c.get_oa_rate([])["oa_rate"] == 0
    # candidate_urls:直链在前、落地页在后、去重
    def loc(url, pdf):
        return UnpaywallLocation(url=url, source="s", url_for_pdf=pdf)
    r = UnpaywallResult("d", True, oa_locations=[
        loc("https://a/l", "https://a/p.pdf"), loc("https://b/l", None),
        loc("https://a/p.pdf", "https://a/p.pdf")],
        best_oa_location=loc("https://a/l", "https://a/p.pdf"))
    assert ld.candidate_urls(r) == ["https://a/p.pdf", "https://a/l", "https://b/l"]
    assert ld.candidate_urls(UnpaywallResult("d", False, [], None)) == []


def test_unpaywall_trust_env_switch():
    assert UnpaywallClient("a@b.edu").session.trust_env is True      # requests 的默认值
    assert UnpaywallClient("a@b.edu", trust_env=False).session.trust_env is False
    assert UnpaywallClient("a@b.edu", timeout=7).timeout == 7


# ------------------------------------------------ VPNDetector

def test_detect_tries_mihomo_then_the_system_proxy_then_common_ports(monkeypatch):
    a = types.SimpleNamespace(proxy_type="mihomo")
    b = types.SimpleNamespace(proxy_type="system")
    c = types.SimpleNamespace(proxy_type="unknown")

    def detector(mihomo=None, system=None, port=None):
        d = VPNDetector()
        monkeypatch.setattr(d, "_detect_mihomo", lambda: mihomo)
        monkeypatch.setattr(d, "_detect_system_proxy", lambda: system)
        monkeypatch.setattr(d, "_detect_common_ports", lambda: port)
        return d
    assert detector(a, b, c).detect() is a                     # Mihomo 最优先
    assert detector(None, b, c).detect() is b
    assert detector(None, None, c).detect() is c
    d = detector()
    assert d.detect() is None and d.detected_proxy is None      # 都没有:如实返回 None
    d = detector(a, b, c)
    assert d.detect() is a and d.detected_proxy is a


def test_detect_mihomo_reads_the_port_from_the_config(monkeypatch, tmp_path):
    exe = tmp_path / "mihomo.exe"
    exe.write_bytes(b"MZ")
    cfg = tmp_path / "config.yaml"
    cfg.write_text("mixed-port: 7891\n", encoding="utf-8")
    monkeypatch.setitem(VPNDetector.VPN_CONFIGS, "mihomo", {
        "executable": str(exe), "config": str(cfg), "default_port": 7890})
    d = VPNDetector()
    asked = []
    monkeypatch.setattr(d, "_test_proxy", lambda url, timeout=5.0: asked.append(url) or True)
    p = d._detect_mihomo()
    assert asked == ["http://127.0.0.1:7891"]
    assert (p.proxy_type, p.host, p.port, p.proxy_url) == ("mihomo", "127.0.0.1", 7891,
                                                           "http://127.0.0.1:7891")
    assert p.config_path == str(cfg) and p.executable == str(exe)
    # 配置是空的:退回默认端口,不崩
    cfg.write_text("", encoding="utf-8")
    asked.clear()
    assert d._detect_mihomo().port == 7890 and asked == ["http://127.0.0.1:7890"]
    # 可执行文件不在:这一步不做
    monkeypatch.setitem(VPNDetector.VPN_CONFIGS, "mihomo", {
        "executable": str(tmp_path / "missing.exe"), "config": str(cfg), "default_port": 7890})
    assert d._detect_mihomo() is None
    # 在,但代理没应答
    monkeypatch.setitem(VPNDetector.VPN_CONFIGS, "mihomo", {
        "executable": str(exe), "config": str(cfg), "default_port": 7890})
    monkeypatch.setattr(d, "_test_proxy", lambda url, timeout=5.0: False)
    assert d._detect_mihomo() is None


def test_detect_system_proxy_reads_the_environment(monkeypatch):
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    d = VPNDetector()
    asked = []
    monkeypatch.setattr(d, "_test_proxy", lambda url, timeout=5.0: asked.append(url) or True)
    assert d._detect_system_proxy() is None             # 没设环境变量
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7890")
    p = d._detect_system_proxy()
    assert asked == ["http://127.0.0.1:7890"] and p.proxy_type == "system"
    assert (p.host, p.port) == ("127.0.0.1", 7890)
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.5:3128")   # https 优先
    p = d._detect_system_proxy()
    assert (p.host, p.port, asked[-1]) == ("10.0.0.5", 3128, "http://10.0.0.5:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://no-port.example")
    assert d._detect_system_proxy().port == 7890        # 没写端口:按默认的 7890
    monkeypatch.setenv("HTTPS_PROXY", "http://[broken")
    assert d._detect_system_proxy() is None            # 解析失败:如实放过


def test_common_ports_and_available_proxies(monkeypatch):
    d = VPNDetector()
    asked = []
    monkeypatch.setattr(d, "_test_proxy",
                        lambda url, timeout=5.0: asked.append(url) or url.endswith(":1080"))
    p = d._detect_common_ports()
    assert p.port == 1080 and p.proxy_type == "unknown"
    assert asked == [f"http://127.0.0.1:{x}" for x in (7890, 10808, 1080)]   # 找到就停
    monkeypatch.setattr(d, "_detect_mihomo", lambda: types.SimpleNamespace(
        proxy_type="mihomo", port=7890, proxy_url="http://127.0.0.1:7890"))
    asked.clear()
    assert [x.port for x in d.get_available_proxies()] == [7890, 1080]      # 同端口不重复
    assert "http://127.0.0.1:7890" not in asked


def test_test_proxy_and_latency_use_the_trust_env_switch(monkeypatch):
    monkeypatch.setattr(VPNDetector, "_test_proxy", REAL_TEST_PROXY)   # 换回原方法,在 requests 层造假
    monkeypatch.setattr(VPNDetector, "TEST_URLS", ["https://t.example"])
    seen = []

    class _Sess:
        def __init__(self):
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url, **kw):
            seen.append(("session", self.trust_env, kw["proxies"], kw["timeout"]))
            return _Resp(200)

    def plain_get(url, **kw):
        seen.append(("plain", None, kw["proxies"], kw["timeout"]))
        return _Resp(200)
    monkeypatch.setattr(requests, "Session", _Sess)
    monkeypatch.setattr(requests, "get", plain_get)
    for det in (VPNDetector(), VPNDetector(trust_env=False), VPNDetector(trust_env=True)):
        assert det._test_proxy("http://127.0.0.1:1") is True
        assert det.test_proxy_latency("http://127.0.0.1:1") >= 0
    assert [x[:2] for x in seen] == ([("plain", None)] * 2 + [("session", False)] * 2
                                     + [("session", True)] * 2)
    assert all(x[2]["https"] == "http://127.0.0.1:1" for x in seen)
    assert (seen[0][3], seen[1][3]) == (5.0, 10.0)            # 探测 5 秒,测延迟 10 秒
    monkeypatch.setattr(requests, "get", _throws(requests.exceptions.ConnectionError()))
    assert VPNDetector()._test_proxy("http://127.0.0.1:1") is False
    assert VPNDetector().test_proxy_latency("http://127.0.0.1:1") == -1.0
    monkeypatch.setattr(requests, "get", lambda url, **kw: _Resp(503))
    assert VPNDetector()._test_proxy("http://127.0.0.1:1") is False


def _mihomo_machine(monkeypatch, tmp_path, *, running=False, with_profile=True):
    """假的本机环境:mihomo.exe 在、订阅目录里有一份配置、没有(或有)正在跑的 mihomo。
    Popen / psutil / sleep 都换成假的——绝不真的启动任何进程。"""
    exe = tmp_path / "mihomo.exe"
    exe.write_bytes(b"MZ")
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    (profiles / "sub.yaml").unlink(missing_ok=True)
    if with_profile:
        (profiles / "sub.yaml").write_text("mixed-port: 7890\n", encoding="utf-8")
    monkeypatch.setenv("MIHOMO_EXE", str(exe))
    monkeypatch.setenv("MIHOMO_PROFILE_DIR", str(profiles))
    launched = []

    class _Proc:
        def __init__(self, name):
            self.info = {"name": name, "exe": str(exe)}

    procs = [_Proc("mihomo.exe")] if running else [_Proc("chrome.exe")]
    monkeypatch.setattr(vd.psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(vd.subprocess, "Popen",
                        lambda args, **kw: launched.append((args, kw)) or object())
    monkeypatch.setattr(vd.time, "sleep", lambda s: None)
    return exe, profiles, launched


def test_start_mihomo_launches_the_kernel_with_the_first_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(VPNDetector, "start_mihomo", REAL_START_MIHOMO)
    exe, profiles, launched = _mihomo_machine(monkeypatch, tmp_path)
    d = VPNDetector()
    monkeypatch.setattr(d, "_test_proxy", lambda url, timeout=5.0: True)
    assert d.start_mihomo() is True
    assert launched[0][0] == [str(exe), "-f", str(profiles / "sub.yaml")]
    assert launched[0][1]["creationflags"] == subprocess.CREATE_NO_WINDOW    # 不弹控制台窗口
    # 等了 10 轮代理都没就绪:如实说没起来
    launched.clear()
    monkeypatch.setattr(d, "_test_proxy", lambda url, timeout=5.0: False)
    assert d.start_mihomo() is False and len(launched) == 1


def test_start_mihomo_reuses_a_running_kernel_and_needs_a_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(VPNDetector, "start_mihomo", REAL_START_MIHOMO)
    exe, profiles, launched = _mihomo_machine(monkeypatch, tmp_path, running=True)
    assert VPNDetector().start_mihomo() is True and launched == []       # 已在运行:不动它
    exe, profiles, launched = _mihomo_machine(monkeypatch, tmp_path, with_profile=False)
    assert VPNDetector().start_mihomo() is False and launched == []      # 没有配置:不启动
    monkeypatch.setenv("MIHOMO_EXE", str(tmp_path / "nowhere.exe"))
    assert VPNDetector().start_mihomo() is False                         # 程序不在:不启动


def test_ensure_proxy_running_detects_then_starts(monkeypatch, tmp_path):
    """原模块的「检测不到就启动 Mihomo」整段逻辑。"""
    _mihomo_machine(monkeypatch, tmp_path)
    found = types.SimpleNamespace(proxy_type="mihomo", proxy_url="http://127.0.0.1:7890")
    d = VPNDetector()
    steps, ready = [], [False]
    monkeypatch.setattr(d, "detect",
                        lambda: steps.append("detect") or (found if ready[0] else None))
    monkeypatch.setattr(d, "start_mihomo",
                        lambda: steps.append("start") or ready.__setitem__(0, True) or True)
    assert d.ensure_proxy_running() is found
    assert steps == ["detect", "start", "detect"]            # 没检测到 → 启动 → 再检测
    steps.clear()
    assert d.ensure_proxy_running() is found and steps == ["detect"]     # 已有:不启动
    monkeypatch.setattr(d, "detect", lambda: None)
    monkeypatch.setattr(d, "start_mihomo", lambda: False)
    assert d.ensure_proxy_running() is None                  # 起不来:如实返回 None


def test_the_mihomo_paths_can_be_overridden_by_environment_variables(monkeypatch, tmp_path):
    def load_fresh():
        spec = importlib.util.spec_from_file_location("_vpn_detector_envtest", vd.__file__)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)          # 按当时的环境变量重新执行一遍模块
        return mod.VPNDetector.VPN_CONFIGS["mihomo"]

    monkeypatch.setenv("MIHOMO_EXE", str(tmp_path / "m.exe"))
    monkeypatch.setenv("MIHOMO_CONFIG", str(tmp_path / "c.yaml"))
    monkeypatch.setenv("MIHOMO_PORT", "7899")
    assert load_fresh() == {"executable": str(tmp_path / "m.exe"),
                            "config": str(tmp_path / "c.yaml"), "default_port": 7899}
    for var in ("MIHOMO_EXE", "MIHOMO_CONFIG", "MIHOMO_PORT"):
        monkeypatch.delenv(var, raising=False)
    assert load_fresh() == {"executable": "D:/mihomo/mihomo.exe",      # 原模块的默认路径
                            "config": "D:/mihomo/config.yaml", "default_port": 7890}


# ------------------------------------------------ SciHubDownloader 的构造

def _fake_vpn_class(monkeypatch, found=None):
    """把模块里的 VPNDetector 换成假类:记录调用了什么、永远返回 found。"""
    calls = []

    class _Fake:
        def __init__(self, trust_env=None):
            calls.append(("new", trust_env))

        def detect(self):
            calls.append("detect")
            return found

        def ensure_proxy_running(self):
            calls.append("ensure")
            return found

    monkeypatch.setattr(sd, "VPNDetector", _Fake)
    return calls


def test_the_default_constructor_is_the_module_behaviour(monkeypatch, tmp_path):
    """``SciHubDownloader()`` 一个参数都不传 = 原模块:建默认输出目录 pdfs/all,自动检测
    本机代理,检测不到就启动 Mihomo(这里全换成假的)。"""
    monkeypatch.chdir(tmp_path)
    found = types.SimpleNamespace(proxy_type="mihomo", proxy_url="http://127.0.0.1:7890")
    calls = _fake_vpn_class(monkeypatch, found)
    d = SciHubDownloader()
    assert calls == [("new", None), "ensure"]
    assert d.output_dir == Path("pdfs/all") and (tmp_path / "pdfs" / "all").is_dir()
    assert (d.timeout, d.require_proxy, d.proxy_switch_interval) == (60, False, 10)
    assert d.current_proxy.proxy_url == "http://127.0.0.1:7890"       # 模块默认的本地代理
    assert d.session.proxies == {"http": "http://127.0.0.1:7890",
                                 "https": "http://127.0.0.1:7890"}
    assert d.session.trust_env is True                                 # requests 的默认值
    assert d._mirror_order == list(SciHubDownloader.SCIHUB_MIRRORS)

    # 检测不到:直连硬试(原模块)
    calls = _fake_vpn_class(monkeypatch)
    d = SciHubDownloader()
    assert calls == [("new", None), "ensure"]
    assert d.current_proxy is None and d.session.proxies == {}

    # require_proxy:原模块的参数,检测不到代理就报错
    calls = _fake_vpn_class(monkeypatch)
    with pytest.raises(RuntimeError) as e:
        SciHubDownloader(require_proxy=True)
    assert "需要代理" in str(e.value)
    assert SciHubDownloader(require_proxy=True,
                            proxy_manager=ProxyManager()).require_proxy is True


def test_auto_vpn_and_start_vpn_are_optional_switches(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    calls = _fake_vpn_class(monkeypatch)
    d = SciHubDownloader(auto_vpn=False, output_dir=None)
    assert calls == [] and d.current_proxy is None       # 关掉自动 VPN:不检测、不启动
    with pytest.raises(RuntimeError):
        SciHubDownloader(auto_vpn=False, require_proxy=True, output_dir=None)
    calls = _fake_vpn_class(monkeypatch)
    SciHubDownloader(start_vpn=False, output_dir=None)
    assert calls == [("new", None), "detect"]            # 只检测,不启动
    # 缺 PyYAML / psutil(模块里 VPNDetector = None):用到自动检测时如实说怎么补
    monkeypatch.setattr(sd, "VPNDetector", None)
    assert SciHubDownloader(auto_vpn=False, output_dir=None).current_proxy is None
    with pytest.raises(RuntimeError) as e:
        SciHubDownloader(output_dir=None)
    assert "PyYAML" in str(e.value) and "psutil" in str(e.value)


def test_proxy_url_and_trust_env_parameters(monkeypatch, tmp_path):
    calls = _fake_vpn_class(monkeypatch)
    d = SciHubDownloader(proxy_url="http://127.0.0.1:7999", output_dir=str(tmp_path))
    assert calls == []                                  # 给了代理:不再自动检测
    # 原模块的 proxy_url 已弃用:不看地址,固定用默认的 127.0.0.1:7890
    assert d.current_proxy.proxy_url == "http://127.0.0.1:7890"
    calls = _fake_vpn_class(monkeypatch)
    d = SciHubDownloader(trust_env=False, output_dir=str(tmp_path))
    assert calls == [("new", False), "ensure"] and d.session.trust_env is False
    assert SciHubDownloader(auto_vpn=False, output_dir=None).output_dir is None
    assert not (tmp_path / "pdfs").exists()             # output_dir=None:不建默认目录


# ------------------------------------------------ Sci-Hub 页面解析与批量

@pytest.mark.parametrize("html, expected", [
    ('<meta name="citation_pdf_url" content="/storage/a.pdf"/>', "https://m.test/storage/a.pdf"),
    ("<script>const u = '/storage/moscow/b.pdf';</script>", "https://m.test/storage/moscow/b.pdf"),
    ("fetch('/storage/ccc.pdf')", "https://m.test/storage/ccc.pdf"),
    ('<a href="/download/123">pdf</a>', "https://m.test/download/123"),
    ('<embed src="//x.storage/e.pdf" type="application/pdf"/>', "https://x.storage/e.pdf"),
    ('<iframe src="/iframe/i.pdf"></iframe>', "https://m.test/iframe/i.pdf"),
    ('<iframe src="https://ads.invalid/start"></iframe>', None),
    ('<iframe src="/ad"></iframe><iframe src="/file.pdf?token=1"></iframe>',
     "https://m.test/file.pdf?token=1"),
    ('<a href="https://other.host/f.pdf">x</a>', "https://other.host/f.pdf"),
    ("<html><body>nothing here</body></html>", None),
])
def test_extract_pdf_url_tries_every_layout(html, expected):
    d = SciHubDownloader(auto_vpn=False, output_dir=None)
    assert d._extract_pdf_url(html, "https://m.test/10.1/x") == expected


def test_scihub_negotiates_only_installed_decoders():
    d = SciHubDownloader(auto_vpn=False, output_dir=None)
    assert d.session.headers["Accept-Encoding"] == requests.utils.default_headers()["Accept-Encoding"]
    assert "https://sci-hub.ee" in d._mirror_order


def test_check_mirrors_reports_every_mirror(monkeypatch):
    def fake_get(url, **kw):
        assert url.endswith("/10.1038/44565")
        if "410" in url:
            return _Resp(410)
        if "down" in url:
            raise requests.exceptions.ConnectTimeout("t")
        if "challenge" in url:
            return _Resp(200, b"<title>Verification - Sci-Hub</title>Please complete the check")
        if "plain" in url:
            return _Resp(200, b"<html>Nothing here</html>")
        return _Resp(200, b'<embed src="//x.storage/test.pdf"/>')
    monkeypatch.setattr(requests, "get", fake_get)
    mirrors = ["https://ok.test", "https://410.test", "https://down.test",
               "https://challenge.test", "https://plain.test"]
    monkeypatch.setattr(SciHubDownloader, "SCIHUB_MIRRORS", mirrors)
    out = SciHubDownloader.check_mirrors(timeout=3, proxies={"https": "http://127.0.0.1:1"})
    assert out[0]["mirror"] == "https://ok.test" and out[0]["ok"]       # 可用的排前面
    assert "PDF" in out[0]["detail"] and out[0]["latency_ms"] >= 0
    assert {r["mirror"] for r in out[1:]} == set(mirrors[1:])
    by = {r["mirror"]: r for r in out}
    assert "验证" in by["https://challenge.test"]["detail"]
    assert "永久下线" in by["https://410.test"]["detail"]
    assert by["https://down.test"]["detail"] and by["https://down.test"]["latency_ms"] is None
    assert not any(r["ok"] for r in out[1:])


def _session(tmp_path, answers):
    """下载器的会话换成按 URL 应答的假函数;不探测代理。"""
    d = SciHubDownloader(proxy_manager=ProxyManager(), output_dir=str(tmp_path))
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        a = answers[url]
        if isinstance(a, BaseException):
            raise a
        return a
    d.session.get = fake_get
    d.proxy_manager.select_best_proxy = lambda *a, **k: None
    return d, calls


def test_download_batch_and_stats(monkeypatch, tmp_path):
    d, calls = _session(tmp_path, {"https://a.test/1": _Resp(200, b"%PDF-1.4 ok"),
                                   "https://a.test/2": _Resp(200, b"%PDF-1.4 ok")})
    d._mirror_order = ["https://a.test"]
    slept, seen = [], []
    monkeypatch.setattr(sd.time, "sleep", lambda s: slept.append(s))
    out = d.download_batch(["1", "1", "2"], output_dir=str(tmp_path), delay=1.5,
                           progress_callback=lambda i, n, r: seen.append((i, n, r.success)))
    assert len(out) == 3 and seen == [(1, 3, True), (2, 3, True), (3, 3, True)]
    assert calls == ["https://a.test/1", "https://a.test/2"]   # 第二篇「1」是缓存命中
    assert slept == [1.5, 1.5]                                 # 只在两篇之间等
    stats = d.get_stats()
    assert (stats["total"], stats["success"], stats["failed"]) == (3, 3, 0)
    d.reset_stats()
    assert d.get_stats() == {"total": 0, "success": 0, "failed": 0, "errors": []}


# ------------------------------------------------ MultiSourceDownloader

def test_multi_source_without_a_proxy_manager_only_uses_unpaywall(tmp_path, monkeypatch):
    dl = MultiSourceDownloader("someone@university.edu", output_dir=str(tmp_path))
    assert dl.scihub is None                               # 原模块的规则:没给代理就没有 Sci-Hub
    assert dl.output_dir == Path(tmp_path) and dl.prefer_unpaywall is True
    monkeypatch.setattr(dl.unpaywall, "query", lambda doi: _oa(pdf="https://r/p.pdf"))
    monkeypatch.setattr(dl.unpaywall, "download_pdf", lambda url, timeout=60: PDF)
    r = dl.download("10.1/x")
    assert r.success and r.source.value == "unpaywall" and Path(r.pdf_path).read_bytes() == PDF
    assert r.unpaywall_available and not r.scihub_tried
    assert r.to_dict()["source"] == "unpaywall"
    # 文件已在:缓存命中,不再请求
    monkeypatch.setattr(dl.unpaywall, "query", _throws(AssertionError("must not ask")))
    r = dl.download("10.1/x")
    assert r.success and r.source.value == "cache"


def test_multi_source_with_a_proxy_manager_falls_back_to_scihub(tmp_path, monkeypatch):
    pm = ProxyManager(default_proxies=[{"name": "p", "host": "127.0.0.1", "port": 1}])
    dl = MultiSourceDownloader("someone@university.edu", proxy_manager=pm,
                               output_dir=str(tmp_path))
    assert dl.scihub.require_proxy is True and dl.scihub.proxy_switch_interval == 10
    assert dl.scihub.output_dir == Path(tmp_path)
    monkeypatch.setattr(dl.unpaywall, "query", lambda doi: None)
    asked = []

    def fake(self, doi, output_dir=None, filename=None, **kw):
        asked.append((filename, kw))
        p = tmp_path / filename
        p.write_bytes(PDF)
        return DownloadResult(doi, True, str(p), None, "scihub")
    monkeypatch.setattr(SciHubDownloader, "download", fake)
    r = dl.download("10.1/x")
    assert r.success and r.source.value == "scihub" and r.scihub_tried
    assert asked == [("10.1_x.pdf", {"max_retries": 2})]       # 原模块的轮数
    dl.download("10.1/x", filename="other.pdf", max_retries=5)
    assert asked[-1] == ("other.pdf", {"max_retries": 5})
    r = dl.download("10.1/y", try_scihub=False)                # 不试 Sci-Hub
    assert not r.success and len(asked) == 2
    stats = dl.get_stats()
    assert (stats["total"], stats["scihub_success"], stats["failed"]) == (3, 2, 1)
    assert stats["total_success_rate"] == pytest.approx(200 / 3)
    dl.reset_stats()
    assert dl.get_stats()["total"] == 0


def test_multi_source_reports_failure_and_honours_prefer_unpaywall(tmp_path, monkeypatch):
    dl = MultiSourceDownloader("someone@university.edu", output_dir=str(tmp_path))
    monkeypatch.setattr(dl.unpaywall, "query", lambda doi: None)
    r = dl.download("10.1/x")
    assert not r.success and r.error == "Unpaywall 无开放获取版本，SciHub 下载失败"
    assert r.source.value == "none" and not r.unpaywall_available
    monkeypatch.setattr(dl.unpaywall, "query", lambda doi: _oa())   # 有 OA 版本但没下到
    monkeypatch.setattr(dl.unpaywall, "download_pdf", lambda url, timeout=60: None)
    r = dl.download("10.1/y")
    assert not r.success and r.unpaywall_available
    monkeypatch.setattr(dl.unpaywall, "query", lambda doi: _oa(is_oa=False))
    r = dl.download("10.1/z")
    assert not r.success and not r.unpaywall_available


def test_multi_source_skips_unpaywall_when_not_preferred(tmp_path, monkeypatch):
    """prefer_unpaywall=False:不问 Unpaywall 就直接 Sci-Hub(原模块修过的 NameError)。"""
    pm = ProxyManager(default_proxies=[{"name": "p", "host": "h", "port": 1}])
    dl = MultiSourceDownloader("someone@university.edu", proxy_manager=pm,
                               output_dir=str(tmp_path), prefer_unpaywall=False)
    asked = []
    monkeypatch.setattr(dl.unpaywall, "query", _throws(AssertionError("must not ask")))
    for ok in (True, False):
        def fake(self, doi, output_dir=None, filename=None, **kw):
            asked.append(doi)
            p = tmp_path / filename
            if ok:
                p.write_bytes(PDF)
            return DownloadResult(doi, ok, str(p) if ok else None,
                                  None if ok else "所有镜像都失败", "scihub")
        monkeypatch.setattr(SciHubDownloader, "download", fake)
        r = dl.download(f"10.1/{int(ok)}")
        assert r.success is ok and r.scihub_tried and not r.unpaywall_available
    assert asked == ["10.1/1", "10.1/0"]


def test_multi_source_batch_and_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(MultiSourceDownloader, "download",
                        lambda self, doi, **kw: MultiSourceResult(
                            doi, True, ld.DownloadSource.CACHE, str(tmp_path / "x.pdf")))
    dl = MultiSourceDownloader("someone@university.edu", output_dir=str(tmp_path))
    seen, slept = [], []
    monkeypatch.setattr(sd.time, "sleep", lambda s: slept.append(s))
    out = dl.download_batch(["a", "b"], delay=0, progress_callback=lambda i, n, r: seen.append(i))
    assert len(out) == 2 and seen == [1, 2] and slept == [0]
    dl3 = create_multi_source_downloader("someone@university.edu", str(tmp_path))
    assert dl3.scihub.require_proxy is True                # 原模块的「默认配置」= 本地代理 + Sci-Hub
    assert dl3.scihub.proxy_manager.proxies[0].port == 7890
    assert dl3.output_dir == Path(tmp_path)


# ------------------------------------------------ 命令行 scripts/downloader_cli.py

@pytest.fixture()
def cli():
    spec = importlib.util.spec_from_file_location(
        "downloader_cli_under_test", ROOT / "scripts" / "downloader_cli.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_email_resolution(cli, monkeypatch, capsys):
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
    with pytest.raises(SystemExit) as e:
        cli.resolve_email(argparse.Namespace(email=None))
    assert e.value.code == 2 and "UNPAYWALL_EMAIL" in capsys.readouterr().err
    monkeypatch.setenv("UNPAYWALL_EMAIL", "env@university.edu")
    assert cli.resolve_email(argparse.Namespace(email=None)) == "env@university.edu"
    assert cli.resolve_email(argparse.Namespace(email=" arg@university.edu ")) == "arg@university.edu"


def test_cli_build_proxy_manager(cli, monkeypatch):
    assert cli.build_proxy_manager() == (None, None)             # 不自动检测:没有代理
    pm, desc = cli.build_proxy_manager(proxy_url="127.0.0.1:7999")
    assert desc == "127.0.0.1:7999" and pm.proxies[0].port == 7999
    pm, desc = cli.build_proxy_manager(proxy_url="http://10.0.0.1:7890")
    assert pm.proxies[0].host == "10.0.0.1"

    class _Found:
        def detect(self):
            return types.SimpleNamespace(proxy_type="mihomo",
                                         proxy_url="http://127.0.0.1:7891")
    monkeypatch.setattr(cli, "VPNDetector", _Found)
    pm, desc = cli.build_proxy_manager(auto_detect=True)         # 原模块 CLI 的自动检测
    assert desc == "http://127.0.0.1:7891" and pm.proxies[0].name == "mihomo"

    class _None:
        def detect(self):
            return None
    monkeypatch.setattr(cli, "VPNDetector", _None)
    assert cli.build_proxy_manager(auto_detect=True) == (None, None)


def test_cli_query_download_and_batch(cli, monkeypatch, tmp_path, capsys):
    class _Client:
        found = types.SimpleNamespace(
            title="A paper", journal="J", year="2020", is_oa=True, has_pdf=True,
            pdf_url="https://r/p.pdf", oa_locations=[])

        def __init__(self, email):
            self.email = email

        def query(self, doi):
            return self.found
    monkeypatch.setattr(cli, "UnpaywallClient", _Client)
    args = argparse.Namespace(email="a@b.edu", doi="10.1/x")
    assert cli.cmd_query(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "doi": "10.1/x", "found": True, "title": "A paper", "journal": "J", "year": "2020",
        "is_oa": True, "has_pdf": True, "pdf_url": "https://r/p.pdf", "oa_location_count": 0}
    _Client.found = None
    assert cli.cmd_query(args) == 1 and json.loads(capsys.readouterr().out)["found"] is False

    made, asked = [], []

    class _DL:
        def __init__(self, email, proxy_manager=None, output_dir="pdfs/all"):
            made.append((email, proxy_manager, output_dir))

        def download(self, doi, filename=None, try_scihub=True, max_retries=2):
            asked.append((doi, try_scihub, max_retries))
            return types.SimpleNamespace(success=True, to_dict=lambda: {"ok": True})

        def get_stats(self):
            return {"total": 2}
    monkeypatch.setattr(cli, "MultiSourceDownloader", _DL)
    monkeypatch.setattr(cli, "SciHubDownloader", object)
    monkeypatch.setenv("UNPAYWALL_EMAIL", "a@b.edu")

    class _None:
        def detect(self):
            return None
    monkeypatch.setattr(cli, "VPNDetector", _None)
    args = argparse.Namespace(email=None, output=str(tmp_path), no_scihub=False,
                              proxy=None, max_retries=4, doi="10.1/x")
    assert cli.cmd_download(args) == 0
    assert asked == [("10.1/x", True, 4)]
    assert made[-1][0] == "a@b.edu" and made[-1][1] is None   # 没检测到代理:只走 Unpaywall
    assert "仅使用 Unpaywall" in capsys.readouterr().err
    assert cli.cmd_download(argparse.Namespace(**{**vars(args), "no_scihub": True})) == 0
    assert asked[-1] == ("10.1/x", False, 4) and "--no-scihub" in capsys.readouterr().err

    seen = []

    class _Batch(_DL):
        def download_batch(self, dois, delay=1.0, progress_callback=None):
            for i, d in enumerate(dois, 1):
                seen.append(d)
                ok = d != "10.1/b"
                progress_callback(i, len(dois), types.SimpleNamespace(
                    success=ok, doi=d, source=types.SimpleNamespace(value="unpaywall"),
                    pdf_path="x" if ok else None, error=None if ok else "fail"))
    monkeypatch.setattr(cli, "MultiSourceDownloader", _Batch)
    (tmp_path / "dois.txt").write_text("# 注释\n10.1/a\n\n10.1/b\n", encoding="utf-8")
    bargs = argparse.Namespace(email="a@b.edu", output=str(tmp_path),
                               file=tmp_path / "dois.txt", delay=0, proxy=None)
    assert cli.cmd_batch(bargs) == 1                        # 有一篇失败
    assert seen == ["10.1/a", "10.1/b"]                    # 空行与注释都跳过
    out = capsys.readouterr().out
    assert '"failed_dois": [' in out and '"10.1/b"' in out and '"total": 2' in out
    (tmp_path / "dois.txt").write_text("# 只有注释\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cli.cmd_batch(bargs)
    assert e.value.code == 2


def test_cli_parser_has_the_standalone_options(cli, monkeypatch, capsys):
    def help_text(argv):
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["downloader_cli"] + argv)
        with pytest.raises(SystemExit) as e:
            cli.main()
        assert e.value.code == 0
        return capsys.readouterr().out
    top = help_text(["--help"])
    for word in ("check", "query", "download", "batch"):        # 四个子命令都还在
        assert word in top, word
    for word in ("--no-scihub", "--proxy", "--max-retries", "--email", "-o"):
        assert word in help_text(["download", "--help"]), word
    assert "--delay" in help_text(["batch", "--help"])
    assert "--timeout" in help_text(["check", "--help"])
