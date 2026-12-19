"""内置 PDF 阅读器:PyMuPDF 把页面渲染成图,Qt 负责显示。

浏览器页面是把 ``/api/papers/{id}/pdf`` 交给浏览器自带的阅读器;app 窗口对应的是这里。
没有用 QtPdf——PySide6 近几个版本的 wheel 里已经不带它,而项目本来就依赖 PyMuPDF
(页数、书签、全文校验都在用),用它渲染不引入任何新东西:一页 30 毫秒上下。

翻页:◀ ▶ / PageUp / PageDown / 方向键 / 滚轮(Ctrl+滚轮缩放)。缩放:适合宽度(默认)、100%、+/−。
用哪个看 PDF 是用户的开关(``app.pdf_reader``):也可以交给系统默认程序。
"""
from __future__ import annotations

from typing import Callable

from PySide6 import QtCore, QtGui, QtWidgets

from . import theme

_PT = 96 / 72                 # "100%": one PDF point (1/72 inch) at the screen's 96 dpi
_MIN_Z, _MAX_Z = 0.2, 8.0


class _ZoomView(QtWidgets.QGraphicsView):
    zoomed = QtCore.Signal(float)             # zoom factor change requested (+1 step / -1 step)

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120.0
            if steps:
                self.zoomed.emit(steps)
            event.accept()
            return
        super().wheelEvent(event)


class PdfReader(QtWidgets.QDialog):
    """One document per window; non-modal (several papers can be open at once)."""

    def __init__(self, data: bytes, title: str, open_external: Callable[[], None] | None = None,
                 parent=None) -> None:
        import pymupdf

        self._pymupdf = pymupdf
        super().__init__(parent)
        self.setWindowTitle(f"{title} · 内置阅读器")
        self.resize(900, 760)
        self._doc = pymupdf.open(stream=data, filetype="pdf")
        self._page = 0
        self._fit_width = True
        self._zoom = _PT
        self._cache: dict[tuple, QtGui.QPixmap] = {}

        n = self._doc.page_count
        bar = QtWidgets.QHBoxLayout()
        bar.addWidget(theme.tool_button("◀ 上一页", "上一页(PageUp / ←)", self.prev_page))
        self.spin = QtWidgets.QSpinBox()
        self.spin.setRange(1, max(n, 1))
        self.spin.valueChanged.connect(lambda v: self.go(v - 1))
        self.spin.setMinimumWidth(64)
        self.spin.setToolTip("页码")
        bar.addWidget(self.spin)
        bar.addWidget(theme.label(f"/ {n} 页"))
        bar.addSpacing(12)
        bar.addStretch(1)
        bar.addWidget(theme.label("缩放", "hint"))
        self.b_out = theme.tool_button("−", "缩小(Ctrl+滚轮)", lambda: self.step_zoom(-1))
        self.b_fit = theme.tool_button("适合宽度", "整页宽度铺满窗口(0)", lambda: self.set_fit_width())
        self.b_fit.setCheckable(True)
        self.b_100 = theme.tool_button("100%", "原始大小", lambda: self.set_zoom(_PT))
        self.b_in = theme.tool_button("+", "放大(Ctrl+滚轮)", lambda: self.step_zoom(1))
        for b in (self.b_out, self.b_fit, self.b_100, self.b_in):
            bar.addWidget(b)
        bar.addSpacing(12)
        if open_external is not None:
            bar.addWidget(theme.button("用系统程序打开", tip="交给系统默认程序(通常是浏览器)打开这篇 PDF",
                                       slot=open_external))
        bar.addWidget(theme.button("关闭", slot=self.close))
        self.view = _ZoomView()
        self.view.zoomed.connect(self.step_zoom)
        self.view.setRenderHints(QtGui.QPainter.RenderHint.Antialiasing
                                 | QtGui.QPainter.RenderHint.TextAntialiasing
                                 | QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        self.view.setDragMode(QtWidgets.QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setAlignment(QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop)
        self.view.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.view.setStyleSheet("background:#e9edf3;")
        self.scene = QtWidgets.QGraphicsScene()
        self.view.setScene(self.scene)
        self._item = self.scene.addPixmap(QtGui.QPixmap())
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.addLayout(bar)
        lay.addWidget(self.view, 1)
        self._show_new_page()

    # ---- navigation --------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802
        self._doc.close()
        super().closeEvent(event)

    def go(self, page: int) -> None:
        self._page = max(0, min(self._doc.page_count - 1, page))
        self._show_new_page()

    def prev_page(self) -> None:
        self.go(self._page - 1)

    def next_page(self) -> None:
        self.go(self._page + 1)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if key in (QtCore.Qt.Key.Key_Left, QtCore.Qt.Key.Key_PageUp):
            self.prev_page()
        elif key in (QtCore.Qt.Key.Key_Right, QtCore.Qt.Key.Key_PageDown, QtCore.Qt.Key.Key_Space):
            self.next_page()
        elif key in (QtCore.Qt.Key.Key_Plus, QtCore.Qt.Key.Key_Equal):
            self.step_zoom(1)
        elif key == QtCore.Qt.Key.Key_Minus:
            self.step_zoom(-1)
        elif key == QtCore.Qt.Key.Key_Home:
            self.go(0)
        elif key == QtCore.Qt.Key.Key_End:
            self.go(self._doc.page_count - 1)
        elif key == QtCore.Qt.Key.Key_0:
            self.set_fit_width()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    # ---- zoom --------------------------------------------------------------
    def _current_zoom(self) -> float:
        if self._fit_width:
            width = self._doc[self._page].rect.width
            return max(_MIN_Z, min(_MAX_Z, (self.view.viewport().width() - 24) / max(width, 1.0)))
        return self._zoom

    def set_fit_width(self) -> None:
        self._fit_width = True
        self.b_fit.setChecked(True)
        self._paint()

    def set_zoom(self, zoom: float) -> None:
        self._fit_width = False
        self.b_fit.setChecked(False)
        self._zoom = max(_MIN_Z, min(_MAX_Z, zoom))
        self._paint()

    def step_zoom(self, steps: float) -> None:
        self.set_zoom(self._current_zoom() * (1.25 ** steps))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit_width:
            self._paint()

    def _show_new_page(self) -> None:
        self._paint()
        self.view.verticalScrollBar().setValue(0)     # a page turn starts at the top
        self.view.horizontalScrollBar().setValue(0)

    def _paint(self) -> None:
        if self._doc.page_count == 0:
            return
        zoom = self._current_zoom()
        key = (self._page, round(zoom, 3))
        if key not in self._cache:
            page = self._doc[self._page]
            pix = page.get_pixmap(matrix=self._pymupdf.Matrix(zoom, zoom), alpha=False)
            image = QtGui.QImage(bytes(pix.samples), pix.width, pix.height, pix.stride,
                                 QtGui.QImage.Format.Format_RGB888).copy()
            self._cache[key] = QtGui.QPixmap.fromImage(image)
            if len(self._cache) > 16:                 # bound the memory: pages × zoom levels
                self._cache.pop(next(iter(self._cache)))
        self._item.setPixmap(self._cache[key])
        self.scene.setSceneRect(self._item.boundingRect())
        self.spin.blockSignals(True)
        self.spin.setValue(self._page + 1)
        self.spin.blockSignals(False)
