"""界面自己的记忆(对应页面的 localStorage):获取链路的下拉选择、回退、每次先问。

只存这三样「这台机器上这个人的使用习惯」,不进配置文件——它们不是项目设置。
数据根下的 ``data/app-ui.ini``;测试里换成内存版。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class KV:
    def get(self, key: str, fallback: str | None = None) -> str | None:
        raise NotImplementedError

    def set(self, key: str, value: Any) -> None:
        raise NotImplementedError


class MemoryKV(KV):
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def get(self, key: str, fallback: str | None = None) -> str | None:
        return self.data.get(key, fallback)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = str(value)


def file_store(root: Path) -> KV:
    """QSettings (.ini) under the data root. Plain text, one file, nothing in the registry."""
    from PySide6 import QtCore

    class _Store(KV):
        def __init__(self) -> None:
            (root / "data").mkdir(parents=True, exist_ok=True)
            self._s = QtCore.QSettings(str(root / "data" / "app-ui.ini"),
                                       QtCore.QSettings.Format.IniFormat)

        def get(self, key: str, fallback: str | None = None) -> str | None:
            v = self._s.value(key)
            return fallback if v is None else str(v)

        def set(self, key: str, value: Any) -> None:
            self._s.setValue(key, str(value))

    return _Store()
