"""代理按需启停的所有权原则。

铁律(skill mihomo-vpn):开启必测节点;任务完成必须关闭——但**只关本项目
自己拉起来的那个**。用户自己的代理进程绝不能被碰。

背景:2026-09-17 IOP(#282)直连时停在 validate.perfdrive.com(Radware),
配好 proxy 后正常下载 via iop(pdf-direct-download)。
"""
import pytest

from lithub.connectors import proxy as pm


class FakeCfg:
    def __init__(self, d):
        self._d = d

    def get(self, key, default=None):
        cur = self._d
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur


def _cfg(**cdp):
    return FakeCfg({"connectors": {"cdp": cdp}})


def test_no_proxy_configured_is_passthrough():
    h = pm.ensure_proxy(_cfg())
    assert h.url is None and h.ready is True and h.started_by_us is False
    assert "未配置" in h.describe()


def test_existing_proxy_is_reused_and_never_owned(monkeypatch):
    monkeypatch.setattr(pm, "_port_open", lambda *a, **k: True)
    monkeypatch.setattr(pm, "_health_ok", lambda *a, **k: True)
    h = pm.ensure_proxy(_cfg(proxy="http://127.0.0.1:7890"))
    assert h.ready is True and h.started_by_us is False and h.proc is None
    # release 对"别人的"进程必须什么都不做
    pm.release_proxy(h)


def test_existing_port_but_dead_node_is_reported(monkeypatch):
    monkeypatch.setattr(pm, "_port_open", lambda *a, **k: True)
    monkeypatch.setattr(pm, "_health_ok", lambda *a, **k: False)
    h = pm.ensure_proxy(_cfg(proxy="http://127.0.0.1:7890",
                             proxy_autostart={"health_url": "https://x.test"}))
    assert h.ready is False and h.started_by_us is False
    assert "节点探测失败" in h.note


def test_missing_proxy_without_autostart_says_so(monkeypatch):
    monkeypatch.setattr(pm, "_port_open", lambda *a, **k: False)
    h = pm.ensure_proxy(_cfg(proxy="http://127.0.0.1:7890"))
    assert h.ready is False and "autostart" in h.note


def test_autostart_exe_missing_is_honest(monkeypatch, tmp_path):
    monkeypatch.setattr(pm, "_port_open", lambda *a, **k: False)
    h = pm.ensure_proxy(_cfg(proxy="http://127.0.0.1:7890",
                             proxy_autostart={"exe": str(tmp_path / "nope.exe")}))
    assert h.ready is False and "不存在" in h.note


def test_autostart_starts_owns_and_releases(monkeypatch, tmp_path):
    """本项目拉起来的:标记所有权,收尾时关掉。"""
    exe = tmp_path / "mihomo.exe"
    exe.write_bytes(b"stub")
    calls = {"terminated": False, "killed": False}
    # 端口只在"内核被拉起之后"才就绪,模拟真实启动过程
    state = {"up": False}

    class FakeProc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            calls["terminated"] = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            calls["killed"] = True

    def fake_popen(*a, **k):
        state["up"] = True
        return FakeProc()

    monkeypatch.setattr(pm, "_port_open", lambda *a, **k: state["up"])
    monkeypatch.setattr(pm, "_health_ok", lambda *a, **k: True)
    monkeypatch.setattr(pm.subprocess, "Popen", fake_popen)

    h = pm.ensure_proxy(_cfg(proxy="http://127.0.0.1:7890",
                             proxy_autostart={"exe": str(exe),
                                              "health_url": "https://x.test"}))
    assert h.started_by_us is True and h.ready is True
    pm.release_proxy(h)
    assert calls["terminated"] is True
