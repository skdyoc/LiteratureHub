"""界面层:主窗口、面板、弹窗。**只有这里 import PySide6**,而且必须在 ``qtsetup.ensure()`` 之后。

这条由本包自己保证,不靠调用方记得:导入 ``lithub.app.ui``(以及它下面的任何模块——Python 总是先执行
包的 ``__init__``)时先把环境准备好(conda 的旧 ICU 抢在系统前面那件事,见 ``qtsetup``)。准备不好就在这里
抛 ``ImportError``,原因原样带着;``lithub.desktop`` 在更早一步已经用同一个函数判断过,所以走不到这。
"""
from .. import qtsetup

qtsetup.ensure()
