"""获取链路:可插拔的 PDF 获取方式。

一条链路回答一个问题——「这一篇的 PDF 怎样弄到本地」;先走哪条、失败后换哪条
由用户在页面上选。契约、以及如何让 AI 照着新增一条链路,见 ``base.py`` 的模块
docstring;内置链路在 ``chains/``,热插拔链路在数据根的 ``extensions/acquire/``。

用法(路由层)::

    from lithub import acquire
    chains, errors = acquire.collect(cfg)      # 内置 + 热插拔,外加加载错误
    info = acquire.describe(chains[0], cfg)    # 给界面的元数据(含 configured)
    acquire.runner.start(chain, paper_ids, cfg=cfg, db=db,
                         skip_group=SKIP_GROUP)   # framework 型

注意:这里不要定义名为 ``chains`` 的函数——``chains/`` 是子包,同名会把子包遮住
(2026-12-07 实测:`from . import chains` 拿到的是函数,没有 ``__path__``)。
"""
from . import registry, runner
from .base import (CANCELLED, CHAIN, DOWNLOADED, ERROR, FRAMEWORK, INCOMPLETE_PDF,
                   NO_ACCESS, NO_OA_VERSION, NO_PDF, NOT_CONFIGURED, WRONG_DOCUMENT,
                   AcquireChain, ChainContext, Switch)

__all__ = [
    "registry", "runner",
    "AcquireChain", "ChainContext", "Switch",
    "FRAMEWORK", "CHAIN", "DOWNLOADED", "NO_PDF", "NO_OA_VERSION", "NO_ACCESS",
    "NOT_CONFIGURED", "CANCELLED", "ERROR", "INCOMPLETE_PDF", "WRONG_DOCUMENT",
    "collect", "get", "describe",
]


def collect(cfg=None):
    """(全部链路, 加载错误)。每次调用都会重扫热插拔目录。"""
    return registry.collect(cfg)


def get(name: str, cfg=None):
    """按 NAME 取链路;没有则 None。"""
    return registry.get(name, cfg)


def describe(chain, cfg=None) -> dict:
    return registry.describe(chain, cfg)
