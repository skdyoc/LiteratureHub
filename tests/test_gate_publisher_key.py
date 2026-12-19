"""Publisher-keyed gate: one supplier = ONE confirmation per batch, even
when its article host, pdf-asset host and watermark host all differ."""
import threading

import pytest

from lithub.main import _cdp_batches, _cdp_gate, _new_cdp_state


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Gate tests must not touch the real library, and must not leave a batch
    behind: a lingering state with state='running' trips the single-flight
    guard of the NEXT test's POST /api/cdp/batch (409) - a failing test here
    once poisoned test_phase8 that way."""
    from lithub import db as db_mod
    import lithub.main as m
    d = db_mod.Database(tmp_path / "gate.db")
    monkeypatch.setattr(m, "db", d)
    # The gate also logs "needs a human decision" through the module-level cfg,
    # i.e. into the REAL data/cdp_batch_errors.log - a fake batch id with a
    # real timestamp in the user's diagnostic log on every test run
    # (noticed 2026-12-07: two "batch #9006" lines from two full runs).
    monkeypatch.setattr(m, "_append_batch_log", lambda *a, **k: None)
    before = set(_cdp_batches)
    yield d
    for bid in set(_cdp_batches) - before:
        _cdp_batches.pop(bid, None)
    d.close()


def _fresh_batch(batch_id):
    """Real batch state (the same factory the worker uses) so the gate always
    sees every key the panel may touch."""
    st = _new_cdp_state([0, 1])
    st["current"] = 0
    _cdp_batches[batch_id] = st
    return st


def _wait_pending(st, timeout: float = 8.0):
    """Wait until the gate has actually published its panel.

    Waiting on pending_key alone raced with _open_panel: a decision written
    in that window landed on a throwaway dict and the gate waited on."""
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        if st.get("pending"):
            return st["pending"]
        _t.sleep(0.05)
    raise AssertionError("gate never published its panel")


def _decide(st, action: str, remember: bool = False):
    """What POST /api/cdp/batch/{id}/decide does - kept here so the gate can be
    tested without an HTTP client."""
    pend = st["pending"] or {}
    pend["decision"] = action
    pend["remember"] = remember
    pend["skip_kind"] = "other"
    st["panel_event"].set()


def test_confirmed_publisher_covers_sibling_hosts():
    """sciencedirect.com confirmed -> pdf.sciencedirectassets.com (same
    strategy 'sciencedirect') must pass WITHOUT prompting again."""
    st = _fresh_batch(9001)
    st["confirmed_domains"].add("sciencedirect")   # human confirmed earlier
    gate = _cdp_gate(9001)
    assert gate("pdf.sciencedirectassets.com") is True
    assert gate("www.sciencedirect.com") is True
    assert st["pending_domain"] is None            # never prompted
    del _cdp_batches[9001]


def test_pending_key_is_the_publisher_name():
    """While a prompt is pending, the answer lands on the STRATEGY name (not
    the raw host) so later sibling hosts are covered."""
    st = _fresh_batch(9003)
    gate = _cdp_gate(9003)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(st)
    assert st["pending_key"] == "mdpi"
    _decide(st, "continue")                 # the human confirmed
    th.join(timeout=10)
    assert out.get("r") is True
    assert st["confirmed_domains"] == {"mdpi"}
    del _cdp_batches[9003]


def test_skip_at_the_gate_answers_and_does_not_reject_the_publisher():
    """phase-9: skipping at the gate must return False (skip this paper) while
    leaving the publisher unconfirmed - the next paper asks again."""
    st = _fresh_batch(9004)
    gate = _cdp_gate(9004)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(st)
    _decide(st, "skip_paper")
    th.join(timeout=10)
    assert out.get("r") is False
    assert "mdpi" not in st["confirmed_domains"], (
        "a per-paper skip must not confirm OR reject the supplier")
    assert st["skipped_paper"] == st["current"]
    del _cdp_batches[9004]


def test_skip_records_the_paper_not_the_publisher(isolated):
    """The bookkeeping a per-paper skip leaves behind: a job row with the
    reason and membership in the user's no-access group - nothing about the
    publisher."""
    import lithub.main as m
    pid, _ = isolated.upsert_paper("gate/skip", import_root="test")
    st = _fresh_batch(9006)
    st["current"] = pid
    gate = _cdp_gate(9006, downloader=None)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(st)
    _decide(st, "skip_paper")
    th.join(timeout=10)
    assert out.get("r") is False
    gid = isolated.group_id_by_name("不可获取-无权限/需付费")
    assert gid and pid in isolated.group_paper_ids(gid)
    jobs = [j for j in isolated.list_jobs(10)
            if j["paper_id"] == pid and j["status"] == "skipped_by_user"]
    assert jobs and "人工跳过" in jobs[0]["detail"]
    assert isolated.paper_skip(pid) is None    # no tick, no memory
    m  # keep the import used
