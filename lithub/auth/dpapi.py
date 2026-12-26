"""Windows DPAPI (current-user scope) wrapper for owner credential files.

Only Windows is supported for protecting the owner credential file.  On any
failure this module raises :class:`DpapiError`; it never falls back to
plaintext storage.  Tests on non-Windows may inject a fake implementation.
"""
from __future__ import annotations

import ctypes
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    pass


class DpapiError(RuntimeError):
    """DPAPI protection/unprotection failed or is unavailable."""


class DpapiUnavailable(DpapiError):
    """DPAPI is not available on this platform (no plaintext fallback)."""


_ENTROPY = b"LiteratureHub.owner-credential.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _require_windows():
    if sys.platform != "win32":
        raise DpapiUnavailable(
            "Windows DPAPI is required to protect owner credentials; "
            "no plaintext fallback is allowed")
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return DATA_BLOB, crypt32, kernel32


def _blob(data: bytes):
    DATA_BLOB, _, _ = _require_windows()
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _out_bytes(blob) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        pass


def protect(data: bytes, *, entropy: bytes = _ENTROPY) -> bytes:
    """Encrypt ``data`` with current-user DPAPI; returns raw ciphertext bytes."""
    if not isinstance(data, (bytes, bytearray)):
        raise DpapiError("plaintext must be bytes")
    if not data:
        raise DpapiError("refusing to protect an empty secret")
    DATA_BLOB, crypt32, kernel32 = _require_windows()
    data_in, _keep1 = _blob(bytes(data))
    ent_in, _keep2 = _blob(entropy)
    out = DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(data_in), None, ctypes.byref(ent_in), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        err = ctypes.get_last_error()
        raise DpapiError(f"CryptProtectData failed (WinError {err})")
    try:
        return _out_bytes(out)
    finally:
        kernel32.LocalFree(out.pbData)


def unprotect(data: bytes, *, entropy: bytes = _ENTROPY) -> bytes:
    """Decrypt ciphertext produced by :func:`protect` (same user)."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise DpapiError("ciphertext is empty")
    DATA_BLOB, crypt32, kernel32 = _require_windows()
    data_in, _keep1 = _blob(bytes(data))
    ent_in, _keep2 = _blob(entropy)
    out = DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(data_in), None, ctypes.byref(ent_in), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        err = ctypes.get_last_error()
        raise DpapiError(f"CryptUnprotectData failed (WinError {err})")
    try:
        return _out_bytes(out)
    finally:
        kernel32.LocalFree(out.pbData)
