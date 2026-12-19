# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Windows build: one folder, console app.

    pyinstaller --noconfirm --clean packaging/LiteratureHub.spec
    (or simply run packaging\\build.bat, which also makes the installer)

Output: dist/LiteratureHub/LiteratureHub.exe (+ _internal/). The program keeps
its config/, data/ and secrets/ NEXT TO the exe (lithub.config.default_root),
so this folder is what the installer ships and what a portable zip contains.
The frontend and the config template are program files: they travel inside
_internal/ (lithub.config.web_dir / PACKAGE_ROOT).

packaging/VERSION is the single source of the version number.
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo,
    VarStruct, VSVersionInfo)

ROOT = Path(SPECPATH).parent            # SPECPATH = packaging/
VERSION = (ROOT / "packaging" / "VERSION").read_text(encoding="utf-8").strip()


def _tuple(text: str) -> tuple:
    parts = [int(p) for p in text.split(".")]
    return tuple((parts + [0, 0, 0, 0])[:4])


version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=_tuple(VERSION), prodvers=_tuple(VERSION),
                      mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                      subtype=0x0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("CompanyName", "LiteratureHub contributors"),
            StringStruct("FileDescription", "LiteratureHub"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "LiteratureHub"),
            StringStruct("LegalCopyright", "MIT License"),
            StringStruct("OriginalFilename", "LiteratureHub.exe"),
            StringStruct("ProductName", "LiteratureHub"),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ])

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "web"), "web"),
        (str(ROOT / "config" / "config.example.json"), "config"),
    ],
    # uvicorn picks its protocol/loop modules by name at start-up, which no
    # static analysis can see
    hiddenimports=collect_submodules("uvicorn") + collect_submodules("lithub"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "tkinter", "pip", "setuptools"],
    noarchive=False,
)


def _dead_weight(entry) -> bool:
    """PyMuPDF 2.x ships ~50 MB of ONNX layout models plus the C++ development
    headers. The app only opens PDFs and reads page counts, text and
    bookmarks, so none of that can ever be loaded."""
    name = entry[0].replace("/", "\\").lower()
    return (name.startswith("pymupdf\\layout\\")
            or name.startswith("pymupdf\\mupdf-devel\\"))


a.datas = [e for e in a.datas if not _dead_weight(e)]
a.binaries = [e for e in a.binaries if not _dead_weight(e)]
if not any("PySide6" in str(e[0]) for e in (a.binaries + a.datas)):
    raise SystemExit("PySide6/Qt libraries were not collected - use packaging\build.bat "
                     "(it puts packaging\build-site on PYTHONPATH)")


pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LiteratureHub",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,               # the console window is the on/off switch
    icon=str(ROOT / "packaging" / "literaturehub.ico"),
    version=version_info,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LiteratureHub",
)
