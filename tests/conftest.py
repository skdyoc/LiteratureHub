"""Shared fixtures: a synthetic paper tree + an isolated app/database per test.

Every fixture uses pytest's ``tmp_path`` as the data root and goes through
lithub.core.bootstrap / WriteLease: tests never open the real data/ folder,
never call the real config, and never bypass the write-lease rule (the
autouse ``forbid_direct_connect`` guard catches raw sqlite3.connect calls
from non-whitelisted lithub modules).
"""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

AIP_MD = """RESEARCH ARTICLE | JULY 19 2023

# Electrochemical performance of a test catalyst at low temperature

Special Collection: Transport Phenomena

Alex Rivera (王晓明) ; Bailey Chen ; Casey Sun

![](images/aaa111.jpg)

Physics of Fluids 35, 076120 (2023)

https://doi.org/10.1063/5.0000000

# Articles You May Be Interested In

# ABSTRACT

The catalyst layer of a small fuel cell operates at a low-temperature
and fully humid condition. This study measures electrochemical performance
across operating points, quantifying current, voltage, and power behavior together
with imaging of the water distribution over the active surface.

Published under an exclusive license by AIP Publishing.

# I. INTRODUCTION

Intro text follows here.
"""

INLINE_MD = """# Experimental study of heat transfer in a compact heat exchanger

Alex Morgan, Harper Navarro, Dana De Silva, and Robin van Okafor

Faculty of Mechanical Engineering, Example University

Abstract. For the largest data centers currently being designed, operation
close to capacity limits can lead to the cooling unit experiencing unstable
flow conditions. This study presents the first experimental investigation of a
compact heat exchanger under such conditions, selected the HX-120
unit and measured it at flow rates 0.5 and 0.6 using thermography and PIV.

# 1 Introduction

Intro text.
"""


def readable_pdf(path):
    """A tiny, structurally valid PDF for eligibility/availability fixtures."""
    import pymupdf
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        path.write_bytes(doc.tobytes())
    return path


def attach_readable_pdf(m, pid):
    from lithub.asset_store import AssetStore
    path = readable_pdf(m.cfg.root / f"valid-{pid}.pdf")
    AssetStore(m.cfg, m.db).observe_file(paper_id=pid, kind="pdf", path=path,
                                         rel_path=path.name, idempotency_key=path.name)


def make_paper(root: Path, name: str, md_text: str, source_name: str | None = None,
               with_pdf: bool = True, with_md: bool = True) -> Path:
    d = root / name
    (d / "images").mkdir(parents=True)
    if with_pdf:
        readable_pdf(d / "paper.pdf")
    if with_md:
        (d / "full.md").write_text(md_text, encoding="utf-8")
    (d / "layout.json").write_text('{"pages": []}', encoding="utf-8")
    (d / "images" / "aaa111.jpg").write_bytes(b"\xff\xd8 fakejpg")
    (d / "source_name.txt").write_text(source_name or name, encoding="utf-8")
    return d


@pytest.fixture()
def papers_root(tmp_path: Path) -> Path:
    root = tmp_path / "papers"
    root.mkdir()
    make_paper(root, "2023_Test_catalyst_low_temperature", AIP_MD)
    make_paper(root, "2025_Experimental_heat_transfer_exchanger", INLINE_MD,
               source_name="2025_Experimental_study_heat_transfer_compact_exchanger")
    # pdf only - exercises the convert/download paths that need remote services
    make_paper(root, "2021_Pdf_only_paper_no_md", "", with_md=False)
    return root


# ---------------------------------------------------------------- test leases

_TEST_LEASES: dict[str, list] = {}
_TEST_LEASE_LOCK = threading.Lock()


def open_test_db(db_path: Path | str, *, root: Path | str | None = None,
                 app_version: str = "pytest"):
    """Open a write Database in a test via a real WriteLease.

    Same lock path reuses an already-open test lease (ref-counted) so tests
    that open a second handle before closing the first keep working; the
    lease is released when the last handle closes (or at test teardown).
    """
    from lithub.core.lock import acquire_write_lease, lock_path_for
    from lithub.db import Database

    p = Path(db_path)
    if root is None:
        root_p = p.parent.parent if p.parent.name.lower() == "data" else p.parent
    else:
        root_p = Path(root)
    key = os.path.normcase(str(lock_path_for(root_p).resolve()))
    with _TEST_LEASE_LOCK:
        entry = _TEST_LEASES.get(key)
        if entry is None:
            lease = acquire_write_lease(root_p, p, app_version=app_version,
                                        heartbeat_interval=3600.0)
            entry = [lease, 0]
            _TEST_LEASES[key] = entry
        entry[1] += 1
        lease = entry[0]
    db = Database.open_write(p, lease=lease, root=root_p)
    orig_close = db.close

    def _close():
        try:
            orig_close()
        finally:
            with _TEST_LEASE_LOCK:
                ent = _TEST_LEASES.get(key)
                if ent is not None and ent[0] is lease:
                    ent[1] -= 1
                    if ent[1] <= 0:
                        _TEST_LEASES.pop(key, None)
                        try:
                            lease.release()
                        except Exception:
                            pass
    db.close = _close
    return db


def _release_test_leases() -> None:
    with _TEST_LEASE_LOCK:
        leases = [e[0] for e in _TEST_LEASES.values()]
        _TEST_LEASES.clear()
    for lease in leases:
        try:
            lease.release()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _cleanup_test_leases():
    yield
    _release_test_leases()


# ---------------------------------------------------------------- fixtures

@pytest.fixture()
def db(tmp_path: Path):
    from lithub.migrations import migrate_database
    from lithub.migrations.v1_to_v2 import create_v1_database

    path = tmp_path / "library.db"
    create_v1_database(path)
    res = migrate_database(path, root=tmp_path)
    assert res["ok"], res
    lock_root = tmp_path / "db-lease"
    lock_root.mkdir(exist_ok=True)
    d = open_test_db(path, root=lock_root)
    yield d
    d.close()


@pytest.fixture(autouse=True)
def _clean_proxy_env(monkeypatch):
    """Tests must not depend on host/IDE proxy variables (e.g. NO_PROXY).

    Tests that exercise proxy behaviour set the variables themselves via monkeypatch.
    """
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                "https_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_real_vpn_probe_or_launch(monkeypatch):
    """整个测试套件都不许真的探测本机代理,更不许启动 Mihomo。

    literature_downloader 原模块的 ``SciHubDownloader()`` 默认会「自动检测本机代理,
    检测不到就启动 D:/mihomo/mihomo.exe」——这是用户要的默认行为,不能改;但测试里
    走到这一步就会(2026-12-07 差点发生):向 google.com / **sci-hub.se** 发探测请求,
    本机上 mihomo.exe 又真实存在,于是真的把它启动起来。所以在 VPNDetector 这一层
    把「探测」换成一律未命中、把「启动」换成直接报错。要测检测器 / 自动启动逻辑
    本身的用例,在自己的测试里再换成按需应答的假对象(monkeypatch 后设的生效)。"""
    from lithub.connectors.literature_downloader.vpn_detector import VPNDetector

    def _no_start(self):
        raise AssertionError("tests must never launch the real Mihomo")

    monkeypatch.setattr(VPNDetector, "_test_proxy", lambda self, url, timeout=5.0: False)
    monkeypatch.setattr(VPNDetector, "start_mihomo", _no_start)


#: modules allowed to call sqlite3.connect directly (architecture whitelist)
ALLOWED_CONNECT_MODULES = frozenset({
    "lithub.db", "lithub.core.bootstrap", "lithub.maintenance",
})


def connect_allowed(module_name: str) -> bool:
    return (module_name in ALLOWED_CONNECT_MODULES
            or module_name.startswith("lithub.migrations"))


@pytest.fixture(autouse=True)
def forbid_direct_connect(monkeypatch):
    """Runtime guard: lithub business modules must not call sqlite3.connect.

    Tests and the whitelisted layers (lithub.db, lithub.core.bootstrap,
    lithub.maintenance, lithub.migrations.*) are allowed.  Production code is
    never patched - this only wraps the function inside the test process.
    """
    real = sqlite3.connect

    def guarded(*args, **kwargs):
        frame = inspect.currentframe().f_back
        mod = str(frame.f_globals.get("__name__", ""))
        if mod == "lithub" or mod.startswith("lithub."):
            if not connect_allowed(mod):
                raise AssertionError(
                    f"direct sqlite3.connect from {mod} is forbidden; use "
                    "Database.open_read/open_write with a WriteLease or "
                    "the bootstrap context")
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", guarded)
    yield guarded


@pytest.fixture()
def client(tmp_path: Path, papers_root: Path):
    """Isolated FastAPI TestClient on a migrated temp DB + bootstrapped context.

    The client carries the desktop_owner Bearer token by default.  For
    unauthenticated checks create a fresh TestClient(m.app) inside the test
    (the active context is reused; this fixture owns and closes it).
    """
    from fastapi.testclient import TestClient
    from lithub.core import bootstrap as core_bootstrap
    from lithub.migrations import migrate_database
    from lithub.migrations.v1_to_v2 import create_v1_database
    import lithub.main as m

    db_path = tmp_path / "api-library.db"
    if not db_path.exists():
        create_v1_database(db_path)
        mig = migrate_database(db_path, root=tmp_path)
        assert mig["ok"], mig
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    local = cfg_dir / "config.local.json"
    if not local.exists():
        local.write_text(json.dumps({
            "app": {"manage_files": "copy"},
            "database": {"path": str(db_path)},
        }, ensure_ascii=False), encoding="utf-8")

    ctx = core_bootstrap.bootstrap(tmp_path, mode="write",
                                   command="pytest-client")
    token = ctx.owner.token("desktop_owner")
    try:
        with TestClient(m.app, headers={
                "Authorization": f"Bearer {token}"}) as c:
            yield c
    finally:
        try:
            m.wait_all_batches(30)
        except Exception:
            pass
        ctx.close()
