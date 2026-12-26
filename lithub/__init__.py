"""LiteratureHub desktop, API and command-line package."""
from pathlib import Path as _Path

__version__ = (_Path(__file__).resolve().parents[1] / "packaging" / "VERSION").read_text(
    encoding="utf-8").strip()

# PySide6 自带的 VC++ 运行库必须赶在任何模块按名字加载到旧版之前进进程——`import pymupdf` 就足以
# 把旧版带进来(这台机器的 --selftest 因此崩过,见 lithub/app/qtsetup.py 的「二」)。整个项目里
# 只有这里一定早于所有其它 import。
from .app import qtsetup as _qtsetup

try:
    _qtsetup.preload_runtime()
except Exception:
    pass    # 一项预防措施,不许它弄坏 `import lithub`;真出事了 qtsetup.ensure() 会如实说明

# Bearer / API tokens must never reach log output (covers child loggers and
# exception tracebacks too): install the record factory on package import.
try:
    from .logging_utils import install_log_redaction as _install_log_redaction

    _install_log_redaction()
except Exception:
    pass
