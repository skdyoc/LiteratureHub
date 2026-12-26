import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lithub.acquire import private_proxy as vpn
from lithub.acquire.base import ChainContext
from lithub.acquire.chains.multisource import Chain
from lithub.config import Config

SAMPLE = b"""
mixed-port: 7890
allow-lan: true
external-controller: '0.0.0.0:9090'
tun: {enable: true}
proxies:
  - {name: node, type: vless, server: test.invalid, port: 443, uuid: nonsecret-test-uuid}
proxy-groups:
  - {name: choose, type: select, proxies: [node]}
rules:
  - MATCH,choose
"""


def test_reject_malformed_no_leak():
    with pytest.raises(RuntimeError) as err:
        vpn.parse(b"proxies: [secret-value")
    assert "secret-value" not in str(err.value)
    with pytest.raises(RuntimeError):
        vpn.parse(SAMPLE.replace(b"[node]", b"[missing]"))


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_subscription_private_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert vpn.install(SAMPLE) == 1
    assert b"nonsecret" not in vpn.subscription_path().read_bytes()
    assert vpn.load()["proxies"][0]["type"] == "vless"
    ctx = SimpleNamespace(option=lambda k: k == "private_vpn")
    with pytest.raises(RuntimeError, match="自动启动"):
        vpn.manager(ctx, {}, None, False)
    vpn.subscription_path().write_bytes(b"corrupt")
    with pytest.raises(RuntimeError, match="解密"):
        vpn.load()


def test_subscription_core_is_isolated_and_cleaned(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(vpn, "executable", lambda: tmp_path / "fake")
    monkeypatch.setattr(vpn, "load", lambda: vpn.parse(SAMPLE))
    stopped, dirs = [], []

    def spawn(args, **kw):
        dirs.append(kw["cwd"])
        cfg = yaml.safe_load(Path(args[-1]).read_text(encoding="utf8"))
        assert cfg["bind-address"] == "127.0.0.1" and not cfg["allow-lan"]
        assert "external-controller" not in cfg and "tun" not in cfg
        assert cfg["proxies"][0]["type"] == "vless" and cfg["rules"] == ["MATCH,choose"]
        assert "nonsecret" not in str(args)
        return SimpleNamespace(pid=9876, poll=lambda: None,
                               terminate=lambda: stopped.append(True), wait=lambda timeout: 0)

    monkeypatch.setattr(vpn.subprocess, "Popen", spawn)
    monkeypatch.setattr(vpn, "_listening", lambda pid, port: pid == 9876)
    cfg = Config({"acquire": {"options": {"multisource": {"private_vpn": True}}}}, tmp_path)
    chain = Chain()
    ctx = ChainContext(cfg, None, 1, chain=chain)
    try:
        dl = chain._scihub(ctx)
        assert dl.session.require_proxy
        assert dl.session.proxies["https"].startswith("http://127.0.0.1:")
        assert not (dirs[0] / "config.yaml").exists()
    finally:
        chain.close_batch(ctx)
    assert stopped == [True] and not dirs[0].exists()


def test_failed_core_never_falls_back_or_leaks_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(vpn, "executable", lambda: tmp_path / "fake")
    monkeypatch.setattr(vpn.subprocess, "Popen",
                        lambda *a, **kw: SimpleNamespace(poll=lambda: 1))
    slot = {}
    with pytest.raises(RuntimeError, match="未改用直连"):
        vpn.start(vpn.parse(SAMPLE), slot, 5)
    assert not slot and not list(vpn.subscription_path().parent.iterdir())


def test_challenge_can_be_skipped_for_one_batch(tmp_path):
    from test_scihub_downloader import _Resp, _downloader, _download
    host = "https://mirror.test"
    url = host + "/10.9999/x"
    page = _Resp(200, b"<title>Verification - Sci-Hub</title>")
    dl, calls, _ = _downloader(tmp_path, {url: page}, [host])
    dl.skip_verification = True
    assert not _download(dl, max_retries=2).success
    assert not _download(dl, doi="10.9999/y", max_retries=2).success
    assert calls == [url] and dl.skipped_verification_hosts == {"mirror.test"}
