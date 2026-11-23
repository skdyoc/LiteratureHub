"""Local PDF integrity checks, shared by every downloader and the converter.

Why a trailer check at all: publishers hand out partial bodies that still
begin with a valid `%PDF` header, so magic bytes alone prove nothing. And
`%%EOF` presence alone proves nothing either — a cut-off download can carry
a `startxref 0 %%EOF` stub plus another 2 KB of objects after it (two such
3.6 KB stubs of 4 MB papers sat in the library for weeks; both were reported
by MinerU as "parsing failed", which hides the real cause).

Calibration on the authoritative library (168 pdfs): every healthy file
carries its LAST `%%EOF` within 1 byte of the end, the two truncated ones
1 753 / 1 984 bytes before it. Requiring the trailer inside the final
`TRAILER_WINDOW` bytes therefore separates them with a wide margin while
still tolerating publisher junk appended after a valid trailer.
"""
from __future__ import annotations

import re
from pathlib import Path

TRAILER = b"%%EOF"
MAGIC = b"%PDF"
#: how far from EOF a legitimate trailer may sit (generous: healthy files
#: measured 0-1 bytes, truncated ones 1.7-2.0 KB)
TRAILER_WINDOW = 1024
#: anything smaller cannot be a usable paper pdf
MIN_SIZE = 1024


def trailer_gap(path: Path, window: int | None = None) -> int | None:
    """Bytes between the LAST `%%EOF` and EOF; None when there is no trailer.

    `tail` is the final `window` bytes (or the whole file when smaller), so
    the gap is exact for every file big enough to be a candidate.
    """
    win = TRAILER_WINDOW if window is None else window
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - win))
            tail = f.read()
    except OSError:
        return None
    i = tail.rfind(TRAILER)
    return None if i < 0 else len(tail) - (i + len(TRAILER))


def _linearized_declared(path: Path, size: int) -> int | None:
    """The `/L` length a linearized header PROMISES, when the file is far
    shorter - i.e. the stub case.

    A 3,865-byte file whose header says `/L 15565672 /Linearized 1` is the
    first 3.8 KB of a 15.5 MB pdf. Its stub trailer sits 831 B before EOF,
    which is INSIDE `TRAILER_WINDOW`, so the gap test alone called it
    complete (live 2026-11-09: papers #331/#473 held such stubs,
    pdf_status=available, 0 pages, every MinerU run failing).
    """
    try:
        with path.open("rb") as f:
            head = f.read(2048)
    except OSError:
        return None
    if b"/Linearized" not in head:
        return None
    vals = [int(m) for m in re.findall(rb"/L\s+(\d+)", head)]
    if not vals:
        return None
    declared = max(vals)
    return declared if size < declared * 0.9 else None


def is_complete(path: Path) -> bool:
    """True only when the file is a pdf whose trailer sits at the end.

    Deliberately strict: a false negative costs one re-download, a false
    positive costs a wasted MinerU upload plus a misleading error message.
    """
    try:
        size = path.stat().st_size
        if size <= MIN_SIZE:
            return False
        with path.open("rb") as f:
            if f.read(4) != MAGIC:
                return False
    except OSError:
        return False
    if _linearized_declared(path, size) is not None:
        return False
    gap = trailer_gap(path)
    return gap is not None and gap < TRAILER_WINDOW


def describe(path: Path) -> str:
    """One-line human diagnosis for the incomplete-pdf error path."""
    try:
        size = path.stat().st_size
    except OSError as e:
        return f"unreadable ({e})"
    if size <= MIN_SIZE:
        return f"{size:,} B - far too small to be a paper pdf"
    declared = _linearized_declared(path, size)
    if declared is not None:
        return (f"{size:,} B but the header declares /L {declared:,} B - "
                f"only the first {size / declared:.0%} of the file arrived")
    gap = trailer_gap(path)
    if gap is None:
        # a trailer further back means the body was cut off mid-file (the
        # published stub case) rather than never written
        far = trailer_gap(path, window=64 * 1024)
        if far is not None:
            return (f"{size:,} B, body cut off — latest %%EOF is {far:,} B "
                    f"before EOF")
        return f"{size:,} B, no %%EOF trailer at all"
    return f"{size:,} B, %%EOF sits {gap:,} B before EOF (not at the end)"
