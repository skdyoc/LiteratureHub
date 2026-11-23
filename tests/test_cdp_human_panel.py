"""CDP 任务面板(整批一个面板)。

设计口径(用户 2026-09-20 定稿):
- 面板随整个批次存在,把原进度弹窗与人机验证弹窗合并成一块,信息集成在一起;
- 面板显示当前篇的状态与浏览器所在页面,按钮由后端 pending.actions 给出;
- **不做任何自动识别**(不判断"这是付费墙"):拿不到 PDF 就静默失败,
  由用户看着面板决定要不要点「跳过本篇」(跳过只作用于当前篇);
- 只有勾选「记住这家出版商」(类别由人自己选)才会跨批次跳过该出版商,可撤销。

这些用例是给以后改代码的人看的护栏。
"""
import time
from pathlib import Path

import pytest


class _GatedCdp:
    """Fake downloader: consults the publisher gate, then keeps "working"
    until the human skips or the loop runs out."""

    never_succeeds = False
    HOST = "pubs.aip.org"

    def __init__(self, *a, **k):
        type(self).last = self
        self.calls = 0

    def start(self): pass
    def stop(self): pass

    def probe_page(self):
        return {"url": "https://pubs.aip.org/aip/jrse/article-abstract/7/5/1",
                "title": "Maximum entropy clustering survey | JEMS"}

    def download_via_doi(self, doi, out_dir, domain_gate=None, progress=None, **k):
        self.calls += 1
        if domain_gate and not domain_gate(self.HOST):
            return {"status": "cancelled", "reason": "gate rejected"}
        if type(self).never_succeeds:
            # a paper that will never deliver (paywall etc.): silent failure -
            # the human is expected to hit 跳过本篇 while this runs
            for i in range(400):
                if progress:
                    progress(f"下载中 {i}")
                time.sleep(0.05)
            return {"status": "error", "reason": "never delivered"}
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "dl.pdf"
        f.write_bytes(b"%PDF-1.4 gated-fake")
        return {"status": "downloaded", "pdf_path": str(f)}


def _paper(m, name="panel/one", doi="10.1063/panel-one"):
    pid, _ = m.db.upsert_paper(name, import_root="test")
    m.db.set_field(pid, "kind", "article", "manual", 1.0)
    m.db.set_field(pid, "doi", doi, "manual", 1.0)
    return pid


def _start(client, m, monkeypatch, ids, never=False):
    monkeypatch.setattr("lithub.connectors.cdp.CdpDownloader", _GatedCdp)
    monkeypatch.setattr(m, "_HUMAN_WAIT_S", 20.0)
    monkeypatch.setattr(_GatedCdp, "never_succeeds", never)
    ui = client.get("/api/version").json()["ui_build"]
    r = client.post("/api/cdp/batch", json={"paper_ids": list(ids), "ui": ui})
    assert r.status_code == 200, r.text
    return r.json()["batch_id"]


def _wait(client, bid, pred, what="condition", timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get(f"/api/cdp/batch/{bid}/progress").json()
        if pred(p):
            return p
        time.sleep(0.1)
    raise AssertionError(f"{what} never happened")


def _answer_gate(client, bid, action="continue"):
    """The first visit to a publisher still pauses for the human."""
    _wait(client, bid, lambda p: (p.get("pending") or {}).get("kind") == "domain_gate",
          what="the publisher gate")
    p = client.get(f"/api/cdp/batch/{bid}/progress").json()
    client.post(f"/api/cdp/batch/{bid}/decide",
                json={"paper_id": p["pending"]["paper_id"], "action": action})
    return p


def _wait_running(client, bid, timeout=30.0, need_publisher=False,
                  need_page=False):
    """Wait for the current paper's "running" card, answering the publisher
    gate on the way (the real batch asks that one first).

    `need_publisher=True` waits until the publisher is known - that is when
    the panel starts offering the 记住 checkbox, because before the browser
    has entered the site nobody (human or code) knows who the publisher is."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get(f"/api/cdp/batch/{bid}/progress").json()
        pend = p.get("pending") or {}
        got = pend.get("kind") == "running"
        if got and need_publisher and not pend.get("publisher"):
            got = False
        if got and need_page and not (pend.get("page") or {}).get("title"):
            got = False
        if got:
            return p
        if pend.get("kind") == "domain_gate":
            client.post(f"/api/cdp/batch/{bid}/decide",
                        json={"paper_id": pend["paper_id"], "action": "continue"})
        elif p["state"] in ("done", "error"):
            return p
        time.sleep(0.1)
    raise AssertionError("the running card never happened")


def _decide(client, bid, pid, action, **kw):
    return client.post(f"/api/cdp/batch/{bid}/decide",
                       json={"paper_id": pid, "action": action, **kw})


def _finish(client, bid, timeout=40.0):
    return _wait(client, bid, lambda p: p["state"] in ("done", "error"),
                 "batch to finish", timeout)


def test_panel_exists_for_the_whole_batch(client, monkeypatch):
    """The panel is not a one-shot popup: while a paper is being worked on it
    shows that paper's card (status + browser page), with 跳过本篇 available
    from the very start - a paper that will never deliver is never an
    invisible dead end."""
    import lithub.main as m
    pid = _paper(m)
    bid = _start(client, m, monkeypatch, [pid], never=True)
    # a card is published the moment the paper starts, and the page info
    # arrives with the publisher gate - wait for the card that has both, or
    # this races with the flow
    p = _wait_running(client, bid, need_page=True)
    pend = p["pending"]
    assert pend["paper_id"] == pid
    assert pend["doi"] == "10.1063/panel-one"
    assert pend["publisher"] == "aip"
    assert pend["actions"] == ["retry", "skip_paper", "cancel"]
    assert "Maximum entropy clustering" in pend["page"]["title"]
    _decide(client, bid, pid, "skip_paper")
    p = _finish(client, bid)
    assert p["items"][str(pid)] == "skipped_by_user"
    assert p["skipped"] == [pid]
    assert m.db.paper_skip(pid) is None               # no tick, no memory


def test_skip_while_the_download_runs(client, monkeypatch):
    """The human hits 跳过本篇 WHILE the flow is running (the paywall case):
    it takes effect at the next stage boundary, not after a timeout."""
    import lithub.main as m
    pid = _paper(m, "panel/run", "10.1063/panel-run")
    bid = _start(client, m, monkeypatch, [pid], never=True)
    _wait_running(client, bid)
    started = time.time()
    _decide(client, bid, pid, "skip_paper")
    p = _finish(client, bid)
    assert p["items"][str(pid)] == "skipped_by_user"
    assert time.time() - started < 20, "skip must not wait for a timeout"
    jobs = [j for j in m.db.list_jobs(20) if j["paper_id"] == pid]
    assert jobs and jobs[0]["status"] == "skipped_by_user"
    gid = m.db.group_id_by_name("不可获取-无权限/需付费")
    assert gid and pid in m.db.group_paper_ids(gid)


def test_a_paper_that_never_delivers_fails_silently(client, monkeypatch):
    """No automatic pause on a failed paper and no automatic classification:
    it is recorded as a plain failure and the batch moves on."""
    import lithub.main as m
    p1 = _paper(m, "panel/s1", "10.1063/panel-s1")
    p2 = _paper(m, "panel/s2", "10.1063/panel-s2")
    bid = _start(client, m, monkeypatch, [p1, p2], never=True)
    _answer_gate(client, bid)          # the gate is not what this test is about
    p = _finish(client, bid, timeout=180.0)
    assert p["state"] == "done"
    # silent failure: recorded as a plain failure, nothing filed as a skip
    assert p["items"][str(p1)] == "error" and p["items"][str(p2)] == "error"
    assert p["skipped"] == []
    assert m.db.paper_skip(p1) is None and m.db.paper_skip(p2) is None
    gid = m.db.group_id_by_name("不可获取-无权限/需付费")
    assert not gid or (p1 not in m.db.group_paper_ids(gid)
                       and p2 not in m.db.group_paper_ids(gid))


def test_gate_panel_skips_only_this_paper(client, monkeypatch):
    """At the publisher gate, 跳过本篇 skips THIS paper only - the publisher
    stays unconfirmed so the next paper asks again."""
    import lithub.main as m
    p1 = _paper(m, "panel/g1", "10.1063/panel-g1")
    p2 = _paper(m, "panel/g2", "10.1063/panel-g2")
    bid = _start(client, m, monkeypatch, [p1, p2])
    _wait(client, bid, lambda p: (p.get("pending") or {}).get("kind") == "domain_gate",
          what="the publisher gate")
    _decide(client, bid, p1, "skip_paper")
    p = _wait(client, bid, lambda p: p["items"].get(str(p1)) == "skipped_by_user",
              what="p1 to be skipped")
    assert m.db.paper_skip(p1) is None      # no tick, no memory
    p = _wait(client, bid, lambda p: (p.get("pending") or {}).get("paper_id") == p2,
              what="p2's own panel")
    _answer_gate(client, bid, action="continue")
    p = _finish(client, bid)
    assert p["items"][str(p2)] == "downloaded"


def test_remember_marks_this_paper_only(client, monkeypatch):
    """Ticking 记住 marks THIS PAPER (and the human picks why - nothing is
    auto-guessed). A publisher is never blocked wholesale: ScienceDirect
    serves both accessible and paid articles (user, 2026-09-20)."""
    import lithub.main as m
    p1 = _paper(m, "panel/m1", "10.1063/panel-m1")
    p2 = _paper(m, "panel/m2", "10.1063/panel-m2")
    bid = _start(client, m, monkeypatch, [p1, p2], never=True)
    _wait_running(client, bid)
    assert _decide(client, bid, p1, "skip_paper", remember=True,
                   kind="needs_payment").status_code == 200
    p = _finish(client, bid)
    # p2 is a separate paper: it keeps being tried, no matter the publisher
    assert p["items"][str(p2)] != "queued"
    sk = m.db.paper_skip(p1)
    assert sk and sk["kind"] == "needs_payment"

    # a later batch leaves the marked paper alone...
    ui = client.get("/api/version").json()["ui_build"]
    r = client.post("/api/cdp/batch",
                    json={"paper_ids": [p1], "ui": ui}).json()
    assert r["eligible"] == []
    assert "已记住" in r["rejected"][0]["reason"]
    # ... while another paper from the SAME publisher is still fair game
    r2 = client.post("/api/cdp/batch",
                     json={"paper_ids": [p2], "ui": ui}).json()
    assert r2["eligible"] == [p2]

    # and the memory is revocable
    assert client.delete(f"/api/paper-skips/{p1}").json()["cleared"] is True
    assert m.db.paper_skip(p1) is None
    assert client.get("/api/paper-skips").json()["skips"] == []


def test_batch_level_stop_works_without_a_card(client, monkeypatch):
    """结束整批 sits in the panel header and must work between papers too."""
    import lithub.main as m
    p1 = _paper(m, "panel/c1", "10.1063/panel-c1")
    p2 = _paper(m, "panel/c2", "10.1063/panel-c2")
    bid = _start(client, m, monkeypatch, [p1, p2], never=True)
    assert client.post(f"/api/cdp/batch/{bid}/decide",
                       json={"action": "cancel"}).status_code == 200
    p = _finish(client, bid)
    assert p["cancelled"] is True


def test_stale_page_aborts_instead_of_waiting(client, monkeypatch):
    """A tab loaded before a code change cannot render the panel: the batch
    must say so (Ctrl+F5) instead of looking hung - exactly what happened live
    on 2026-09-20."""
    import lithub.main as m
    pid = _paper(m, "panel/st1", "10.1063/panel-st1")
    bid = _start(client, m, monkeypatch, [pid], never=True)
    deadline = time.time() + 40
    p = {"state": "running"}
    while time.time() < deadline:
        p = client.get(f"/api/cdp/batch/{bid}/progress?ui=1-1").json()
        if p["state"] in ("done", "error"):
            break
        time.sleep(0.2)
    assert p["state"] == "error", f"stale UI must abort, got {p['state']}"
    assert p["ui_stale"] is True
    jobs = [j for j in m.db.list_jobs(20) if j["id"] == bid]
    assert jobs and "Ctrl+F5" in jobs[0]["detail"]


def test_decide_validates_input(client, monkeypatch):
    import lithub.main as m
    pid = _paper(m, "panel/v1", "10.1063/panel-v1")
    bid = _start(client, m, monkeypatch, [pid])
    _wait(client, bid, lambda p: bool(p.get("pending")), what="a panel")
    assert _decide(client, bid, pid, "nonsense").status_code == 422
    assert _decide(client, bid, pid + 999, "skip_paper").status_code == 409
    assert _decide(client, bid, pid, "skip_paper").status_code == 200
    _finish(client, bid)


class _DownloadsThenHumanRetries:
    """The PDF lands on disk, then the human hits 重试本篇 in the instant
    before the worker moves it into the managed library.

    Live #952 (2026-10-19, IOP paper 355): the retry request was consumed by
    the "landing" status refresh, the raised _RetryRequested escaped the
    download retry handler and the paper was recorded as error - while its
    PDF sat complete in data/downloads/.  A successful download must always
    finish landing."""

    def __init__(self, *a, **k):
        pass

    def start(self): pass
    def stop(self): pass

    def download_via_doi(self, doi, out_dir, domain_gate=None,
                         progress=None, **k):
        out_dir.mkdir(parents=True, exist_ok=True)
        f = out_dir / "landing.pdf"
        f.write_bytes(b"%PDF-1.4 landing-retry")
        import lithub.main as m
        for st in m._cdp_batches.values():
            if st.get("state") == "running":
                (st.get("pending") or {})["request"] = "retry"
        return {"status": "downloaded", "pdf_path": str(f)}


def test_retry_clicked_after_download_still_lands_the_pdf(client, monkeypatch):
    import lithub.main as m
    pid = _paper(m, "panel/landing", "10.1063/panel-landing")
    monkeypatch.setattr("lithub.connectors.cdp.CdpDownloader",
                        _DownloadsThenHumanRetries)
    ui = client.get("/api/version").json()["ui_build"]
    bid = client.post("/api/cdp/batch",
                      json={"paper_ids": [pid], "ui": ui}).json()["batch_id"]
    p = _finish(client, bid)
    assert p["items"][str(pid)] == "downloaded"
    assert p["results"][-1]["status"] == "downloaded"
    f = m.db.get_file(pid, "pdf")
    assert f is not None
    assert Path(f["path"]).read_bytes() == b"%PDF-1.4 landing-retry"
    assert m.db.paper_row(pid)["pdf_status"] == "available"
    assert p["skipped"] == []


def test_batch_rejects_papers_archived_as_unobtainable(client, monkeypatch):
    """The 「不可获取-无权限/需付费」 group is the human's archive: every
    跳过本篇 files the paper there, and a paper put there by hand carries
    the same verdict. A batch must not retry them (live 2026-10-19: paper
    #271 was in the group and still ran)."""
    import lithub.main as m
    pid = _paper(m, "panel/arch", "10.1063/panel-arch")
    gid = m.db.group_id_by_name(m.SKIP_GROUP, create=True)
    m.db.group_add_papers(gid, [pid])
    monkeypatch.setattr("lithub.connectors.cdp.CdpDownloader", _GatedCdp)
    ui = client.get("/api/version").json()["ui_build"]
    r = client.post("/api/cdp/batch",
                    json={"paper_ids": [pid], "ui": ui}).json()
    assert r["eligible"] == []
    assert len(r["rejected"]) == 1
    assert "已归档" in r["rejected"][0]["reason"]
