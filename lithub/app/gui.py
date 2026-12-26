"""app 模式的入口(``lithub.desktop`` 在界面 = app 时调它):QApplication、主窗口、事件循环。

谁启动谁关闭:自己的服务在后台线程里(``lithub.desktop._serve_in_thread``),主线程跑 Qt 事件循环;
窗口关了,``MainWindow.closeEvent`` 已经向服务发了 ``POST /api/v1/shutdown``——那个请求会取消批次、关掉专用
Chrome、最后结束整个进程,``lithub.desktop.main`` 要等它跑完(所以这里把「发没发出去」一并返回)。
"""
from __future__ import annotations

from pathlib import Path

from . import qtsetup


def run_app(base: str, owns_service: bool, token: str | None = None,
            root: Path | None = None) -> tuple[int, bool]:
    """Start the native Qt window and return (exit_code, shutdown_sent)."""
    preloaded = qtsetup.ensure()
    from PySide6 import QtCore, QtGui, QtWidgets
    from .ui import theme
    from .ui.main_window import MainWindow
    if QtWidgets.QApplication.instance() is None:
        QtGui.QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(["LiteratureHub"])
    app.setApplicationName("LiteratureHub")
    theme.apply(app)
    win = MainWindow(base, owns_service=owns_service, token=token, root=root)
    win.boot()
    win.show()
    if root is not None:
        from ..core.catalog import note_opened
        try:
            note_opened(root)
        except OSError:
            # Failing to update local history must not prevent access to the library.
            print("[app] 无法保存文献库最近使用时间", flush=True)
    if preloaded:
        print(f"[app] Qt 导入之前预加载了系统 ICU({', '.join(preloaded)})", flush=True)
    app.exec()
    try:
        win.api.close()
    except Exception:
        pass
    return win.exit_code, bool(getattr(win, "shutdown_sent", False))
