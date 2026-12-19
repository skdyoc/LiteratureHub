"""Shared fixtures: a synthetic paper tree + an isolated app/database per test."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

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


def make_paper(root: Path, name: str, md_text: str, source_name: str | None = None,
               with_pdf: bool = True, with_md: bool = True) -> Path:
    d = root / name
    (d / "images").mkdir(parents=True)
    if with_pdf:
        (d / "paper.pdf").write_bytes(b"%PDF-1.4 fake-bytes-" + b"x" * 128)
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


@pytest.fixture()
def db(tmp_path: Path):
    from lithub.db import Database
    d = Database(tmp_path / "library.db")
    yield d
    d.close()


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


@pytest.fixture()
def client(tmp_path: Path, papers_root: Path):
    from fastapi.testclient import TestClient
    import lithub.main as m
    from lithub.config import Config

    old_db = m.db
    old_cfg = m.cfg
    # swap BOTH db and cfg: the auto-copy hook uses cfg.root to decide
    # where data/library goes — without this, test PDFs land in the real one
    m.db = type(old_db)(tmp_path / "api-library.db")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    (cfg_dir / "config.local.json").write_text(
        '{"app": {"manage_files": "copy"}, '
        '"database": {"path": "' + str(tmp_path / "api-library.db").replace("\\", "\\\\") + '"}}',
        encoding="utf-8")
    m.cfg = Config.load(tmp_path)
    try:
        with TestClient(m.app) as c:
            yield c
    finally:
        import lithub.main as _m
        try:
            _m.wait_all_batches(30)
        except Exception:
            pass
        m.db.close()
        m.db = old_db
        m.cfg = old_cfg
