"""Local Windows release checks. Verification never executes a selected file."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re

from .. import __version__

RELEASES_URL = "https://github.com/skdyoc/LiteratureHub/releases"
_NUMBER = r"(?:0|[1-9][0-9]{0,4})"
_VERSION = rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}"
_SETUP = re.compile(rf"LiteratureHub-Setup-({_VERSION})\.exe", re.I | re.ASCII)


def _binary_version(path: Path) -> tuple[int, ...]:
    """Read VS_FIXEDFILEINFO as data without running or loading the installer."""
    import ctypes as c
    from ctypes import wintypes as w
    version = c.WinDLL("version.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    size = version.GetFileVersionInfoSizeW
    size.argtypes, size.restype = [w.LPCWSTR, c.c_void_p], w.DWORD
    read = version.GetFileVersionInfoW
    read.argtypes, read.restype = [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p], w.BOOL
    query = version.VerQueryValueW
    query.argtypes = [c.c_void_p, w.LPCWSTR, c.POINTER(c.c_void_p), c.POINTER(w.UINT)]
    query.restype = w.BOOL
    length = size(str(path), None)
    if not 0 < length <= 4 * 1024 * 1024:
        raise ValueError("安装包没有有效的 Windows 版本信息。")
    data = c.create_string_buffer(length)
    ptr, count = c.c_void_p(), w.UINT()
    if (not read(str(path), 0, length, data) or
            not query(data, "\\", c.byref(ptr), c.byref(count)) or
            not ptr.value or count.value < 52):
        raise ValueError("无法读取安装包版本。")
    fields = c.cast(ptr, c.POINTER(w.DWORD))
    if fields[0] != 0xFEEF04BD:
        raise ValueError("安装包版本信息损坏。")
    return fields[2] >> 16, fields[2] & 0xffff, fields[3] >> 16, fields[3] & 0xffff


def verify_installer(path: Path, current: str = __version__) -> dict:
    path = Path(path).absolute()
    match = _SETUP.fullmatch(path.name)
    if not match or not path.is_file() or path.is_symlink():
        raise ValueError("请选择原名为 LiteratureHub-Setup-版本号.exe 的安装包。")
    manifest = path.with_name("SHA256SUMS")
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("请把同一版本的 SHA256SUMS 校验文件放到安装包旁边。")
    with manifest.open("rb") as f:
        raw = f.read(65537)
    if len(raw) > 65536:
        raise ValueError("校验文件过大，请重新下载。")
    hashes = []
    for line in raw.decode("utf-8-sig").splitlines():
        item = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if item and item[2].lower() == path.name.lower():
            hashes.append(item[1].lower())
    if len(hashes) != 1:
        raise ValueError("校验文件中缺少此安装包的唯一记录，请核对版本。")
    digest = hashlib.sha256()
    before = path.stat()
    with path.open("rb") as f:
        while block := f.read(1024 * 1024):
            digest.update(block)
    if digest.hexdigest() != hashes[0]:
        raise ValueError("文件校验失败。请勿运行此安装包，请从可信来源重新下载。")
    target = tuple(map(int, match[1].split(".")))
    if os.name == "nt" and _binary_version(path) != (*target, 0):
        raise ValueError("安装包内的版本与文件名不符，请重新下载。")
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("验证期间安装包有变化，请重新校验。")
    local = tuple(map(int, current.split(".")))
    state = "upgrade" if target > local else "downgrade" if target < local else "same"
    return {"version": match[1], "state": state, "sha256": hashes[0],
            "path": str(path), "bytes": before.st_size}
