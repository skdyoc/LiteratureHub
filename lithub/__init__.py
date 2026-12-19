"""LiteratureHub - local literature management MVP (phase 01)."""
__version__ = "1.1.0"

# PySide6 自带的 VC++ 运行库必须赶在任何模块按名字加载到旧版之前进进程——`import pymupdf` 就足以
# 把旧版带进来(这台机器的 --selftest 因此崩过,见 lithub/app/qtsetup.py 的「二」)。整个项目里
# 只有这里一定早于所有其它 import。
from .app import qtsetup as _qtsetup

try:
    _qtsetup.preload_runtime()
except Exception:
    pass    # 一项预防措施,不许它弄坏 `import lithub`;真出事了 qtsetup.ensure() 会如实说明
