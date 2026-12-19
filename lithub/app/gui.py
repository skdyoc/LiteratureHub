"""app 模式的入口(``lithub.desktop`` 在界面 = app 时调它):QApplication、主窗口、事件循环。

谁启动谁关闭:自己的服务在后台线程里(``lithub.desktop._serve_in_thread``),主线程跑 Qt 事件循环;
窗口关了,``MainWindow.closeEvent`` 已经向服务发了 ``POST /api/shutdown``——那个请求会取消批次、关掉专用
Chrome、最后结束整个进程,``lithub.desktop.main`` 要等它跑完(所以这里把「发没发出去」一并返回)。
"""
from __future__ import annotations

from . import qtsetup


def run_app(base: str, owns_service: bool) -> tuple[int, bool]:
    """-> (退出码, 关窗口时是否已向自己的服务发出停止请求)。
    这是整个 app 唯一的入口函数——界面上任何一个控件都不经过它,所以它只能靠专门的测试来验证
    (``tests/test_app_gui.py`` 的入口用例;2026-12-08 这里的一个拼错的 Qt 名字让窗口根本开不出来,
    而其余测试全绿)。"""
    preloaded = qtsetup.ensure()          # must come before the first import of PySide6

    from PySide6 import QtCore, QtGui, QtWidgets

    from .ui import theme
    from .ui.main_window import MainWindow

    # 125% / 150% 缩放的屏幕上不要把缩放比四舍五入成整数倍(必须在 QApplication 建立之前设)
    QtGui.QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["LiteratureHub"])
    app.setApplicationName("LiteratureHub")
    theme.apply(app)
    win = MainWindow(base, owns_service=owns_service)
    win.boot()
    win.show()
    if preloaded:
        print(f"[app] Qt 导入之前预加载了系统 ICU({', '.join(preloaded)}):"
              "环境里有一份旧副本抢在系统前面(conda 的 Library\\bin 常见)", flush=True)
    app.exec()
    try:
        win.api.close()
    except Exception:
        pass
    return win.exit_code, bool(getattr(win, "shutdown_sent", False))
