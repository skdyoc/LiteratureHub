# -*- coding: utf-8 -*-
"""PyInstaller build hook: make Qt importable in every build subprocess.

``packaging\build.bat`` puts this directory on PYTHONPATH while PyInstaller
runs.  PyInstaller's PySide6 hooks run in isolated subprocesses and
``import PySide6.QtCore`` directly (they do not go through lithub.app.qtsetup);
this calls qtsetup.prepare() before any other module can pull in an older
VC++ runtime, so the Qt libraries are actually collected into the build.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    from lithub.app import qtsetup
    qtsetup.prepare()
except Exception as exc:  # never break unrelated processes that inherit PYTHONPATH
    print(f"lithub build: qtsetup.prepare() failed: {type(exc).__name__}: {exc}",
          file=sys.stderr)
