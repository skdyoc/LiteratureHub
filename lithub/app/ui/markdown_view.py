"""Markdown 预览:显示后端渲染好的**安全** HTML(``/api/papers/{id}/markdown``,白名单净化在服务端)。

两点与浏览器不同,必须自己接上:

- 图片:HTML 里是 ``/api/papers/{id}/images/{name}``,浏览器会自己取;这里 ``loadResource``
  经**同一个 HTTP 客户端**取(app 可能附着在别人起的服务上,不走任何别的通道),取一次就缓存;
- 链接:点了不在这个界面里跳转,而是交给系统浏览器打开。
"""
from __future__ import annotations

from typing import Callable

from PySide6 import QtCore, QtGui, QtWidgets


class MarkdownView(QtWidgets.QTextBrowser):
    def __init__(self, fetch: Callable[[str], bytes], base_url: str, parent=None) -> None:
        super().__init__(parent)
        self._fetch = fetch
        self.base = base_url.rstrip("/") + "/"
        self._cache: dict[str, object] = {}
        self.document().setBaseUrl(QtCore.QUrl(self.base))
        self.setOpenLinks(False)              # links are handled by anchorClicked below
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._open_link)

    def show_html(self, html: str) -> None:
        self.setHtml(html)

    def clear_cache(self) -> None:
        self._cache.clear()

    def _open_link(self, url: QtCore.QUrl) -> None:
        if url.scheme() in ("http", "https", "mailto") and not url.toString().startswith(self.base):
            QtGui.QDesktopServices.openUrl(url)
        # anything inside this service (an anchor, a paper route) is not navigated to from here

    def loadResource(self, rtype: int, name: QtCore.QUrl):  # noqa: N802 (Qt name)
        url = name.toString()
        if url in self._cache:
            return self._cache[url]
        if url.startswith(self.base):
            try:
                data = self._fetch(url)
            except Exception:
                self._cache[url] = None
                return None
            image = QtGui.QImage.fromData(data)
            value = image if not image.isNull() else None
            self._cache[url] = value
            return value
        return super().loadResource(rtype, name)
