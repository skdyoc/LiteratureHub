from types import SimpleNamespace
import requests
import pytest
from lithub.acquire import download_session as mod


def test_transfer_reports_actual_bytes_and_cancellation(monkeypatch):
    now = iter([0., .25, .30, .75])
    monkeypatch.setattr(mod, "monotonic", lambda: next(now))
    log = []
    with mod.DownloadSession(requests.Session(), False) as s:
        s.begin(log.append, cancelled=lambda: len(log) >= 2)
        response = SimpleNamespace(iter_content=lambda **kw: iter([b"x"*256]*5))
        assert len(b"".join(s.pdf_chunks(response))) == 768
        assert len(log) == 2 and "768 字节" in log[-1] and "1.00 KiB/s" in log[-1]


def test_request_reports_phase_timeout_and_never_logs_credentials(monkeypatch):
    monkeypatch.setattr(requests.Session, "send", lambda *a, **kw: "offline")
    log = []
    with mod.DownloadSession(requests.Session(), False) as s:
        s.begin(log.append)
        req = requests.Request("GET", "https://test.invalid/key?token=private").prepare()
        assert s.send(req, stream=True, timeout=(3, 6)) == "offline"
        assert "获取 PDF" in log[0] and "3 秒" in log[0] and "private" not in log[0]
        assert "key" not in log[0]
        s.begin(log.append, cancelled=lambda: True)
        with pytest.raises(requests.RequestException):
            s.send(req)
        assert s.attempts == 0
