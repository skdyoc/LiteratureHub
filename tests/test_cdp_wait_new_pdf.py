"""Regressions for the 2026-09-17 PDF-freshness/完整性 failures.

Two live bugs from the same batch:

1. #278 deadlock - a stale SAME-NAMED pdf made wait_new_pdf's name-only
   freshness test reject the real download: the file sat on disk while the
   UI stayed on "Wiley 直链下载中…" until the window expired.
2. #277/#302 poison - truncated downloads (3,865-byte heads; 302's own
   header declared /L 3976851) still start with %PDF and clear the >1KB
   bar, so the old checks accepted them as "downloaded" and marked
   pdf_status=available. Every later MinerU conversion failed on them.

Freshness is now (mtime, size)-aware and completeness requires the %%EOF
trailer.
"""
import os
import time
from pathlib import Path

import pytest

from lithub.connectors.cdp import CdpDownloader

# a minimal *complete* pdf: %PDF magic + body + the %%EOF trailer
GOOD = b"%PDF-1.4\n" + b"y" * 4096 + b"\n%%EOF\n"
# a truncated one: correct magic, big enough, but the trailer never arrived
HEAD = b"%PDF-1.5\n" + b"x" * 4096


def _dl(tmp_path: Path) -> CdpDownloader:
    # Chrome is never started here: wait_new_pdf only touches the filesystem
    return CdpDownloader("chrome.exe", tmp_path / "profile", 9222)


def _snap(d: Path) -> dict:
    return {p.name: (p.stat().st_mtime, p.stat().st_size)
            for p in d.iterdir() if p.is_file()}


# ---- bug 1: same-named leftovers ------------------------------------------

def test_same_name_redownload_counts_as_fresh(tmp_path):
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    stale = dl_dir / "paper.pdf"
    stale.write_bytes(GOOD)
    snap = _snap(dl_dir)                    # the leftover is in the snapshot
    # same name re-downloaded: new content, newer mtime (overwrite case)
    stale.write_bytes(GOOD + b"more")
    future = time.time() + 5
    os.utime(stale, (future, future))
    assert dl.wait_new_pdf(snap, dl_dir, timeout=3) == stale


def test_untouched_leftover_is_not_reported(tmp_path):
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "paper.pdf").write_bytes(GOOD)
    snap = _snap(dl_dir)
    assert dl.wait_new_pdf(snap, dl_dir, timeout=2) is None


def test_brand_new_name_is_reported(tmp_path):
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    snap = _snap(dl_dir)
    fresh = dl_dir / "fresh.pdf"
    fresh.write_bytes(GOOD)
    assert dl.wait_new_pdf(snap, dl_dir, timeout=3) == fresh


def test_legacy_set_snapshot_still_works(tmp_path):
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "paper.pdf").write_bytes(GOOD)
    assert dl.wait_new_pdf({"paper.pdf"}, dl_dir, timeout=2) is None
    other = dl_dir / "other.pdf"
    other.write_bytes(GOOD)
    assert dl.wait_new_pdf({"paper.pdf"}, dl_dir, timeout=3) == other


# ---- bug 2: truncated downloads must never count --------------------------

def test_truncated_pdf_is_never_accepted(tmp_path):
    """A %PDF head with no %%EOF is a half download, not a result."""
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "head.pdf").write_bytes(HEAD)
    assert dl.wait_new_pdf({}, dl_dir, timeout=2) is None


def test_complete_pdf_is_accepted(tmp_path):
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    good = dl_dir / "good.pdf"
    good.write_bytes(GOOD)
    assert dl.wait_new_pdf({}, dl_dir, timeout=3) == good


def test_pdf_is_complete_rules(tmp_path):
    truncated = tmp_path / "trunc.pdf"
    truncated.write_bytes(HEAD)
    assert CdpDownloader._pdf_is_complete(truncated) is False

    full = tmp_path / "full.pdf"
    full.write_bytes(GOOD)
    assert CdpDownloader._pdf_is_complete(full) is True

    tiny = tmp_path / "tiny.pdf"
    tiny.write_bytes(b"%PDF-1.4%%EOF")      # under the 1KB bar
    assert CdpDownloader._pdf_is_complete(tiny) is False


# ---- panel actions during the wait (live 2026-10-19, paper #271) -----------

def test_tick_runs_while_waiting_and_can_abort(tmp_path):
    """A long download must not hold a 跳过本篇 click hostage until the window
    expires: the batch passes its progress callback as tick, and the human's
    action (HumanActionRequested) must escape the wait."""
    from lithub.connectors.cdp_publishers._base import HumanActionRequested
    dl = _dl(tmp_path)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    calls = []

    class Skip(HumanActionRequested):
        pass

    def tick():
        calls.append(time.time())
        raise Skip()

    with pytest.raises(Skip):
        dl.wait_new_pdf({}, dl_dir, timeout=30, tick=tick, tick_every=0)
    assert calls, "tick must run while waiting"
