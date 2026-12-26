"""Portable Windows path rules for assets (2.0).

The rules are deliberately centralised here so that migration, the AssetStore
and the serving layer never disagree about what "the same relative path"
means:

* relative asset paths are stored with POSIX ``/`` separators;
* every component is Unicode NFC normalised and has trailing spaces/dots
  stripped;
* absolute paths, drive letters, UNC paths, control characters, Windows
  illegal characters, ``.``/``..`` and reserved device names are refused;
* comparisons use an explicit ``path_key = casefold(NFC(path))`` instead of
  SQLite's ASCII-only ``NOCASE``;
* long paths are only prefixed with ``\\\\?\\`` / ``\\\\?\\UNC\\`` at the I/O
  boundary - the stored form stays clean.

These functions never touch the filesystem unless explicitly documented and
never resolve symlinks/junctions for stored path keys.
"""
from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

_LP_PREFIX = "\\\\?\\"
_UNC_LP_PREFIX = "\\\\?\\UNC\\"
_ILLEGAL_CHARS = set('<>:"|?*')
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
#: measured on this tree (Win10/NTFS): plain files open at 259 chars, mkdir
#: already fails at 248.  240 keeps every plain path below the mkdir cliff.
LONG_THRESHOLD = 240
MAX_FILENAME_UTF16 = 255


class PathValidationError(ValueError):
    """The supplied relative path is unsafe or not a Windows path."""


class PathCollisionError(PathValidationError):
    """Two paths map to the same case-insensitive NFC path key."""


def strip_long_prefix(value: str | Path) -> str:
    """Remove ``\\\\?\\`` / ``\\\\?\\UNC\\`` without touching the rest."""
    s = str(value)
    if s[:8].lower() == _UNC_LP_PREFIX.lower():
        return "\\\\" + s[8:]
    if s[:4] == _LP_PREFIX or s[:4].lower() == _LP_PREFIX.lower():
        return s[4:]
    return s


def add_long_prefix(value: str | Path) -> str:
    """Add the Windows extended-length prefix when it is not present yet.

    UNC paths need ``\\\\?\\UNC\\server\\share`` - naively prepending ``\\\\?\\``
    to ``\\\\server\\share`` produces an invalid path (fixed here too).
    """
    s = str(value)
    if s[:4] == _LP_PREFIX or s[:4].lower() == _LP_PREFIX.lower():
        return s
    if s.startswith("\\\\"):
        return _UNC_LP_PREFIX + s[2:]
    return _LP_PREFIX + s


def to_long_path(value: str | Path) -> Path:
    return Path(add_long_prefix(str(value)))


def maybe_long_path(value: str | Path, *, threshold: int = LONG_THRESHOLD) -> Path:
    """Return an extended-length Path only when the plain path is long."""
    p = Path(value)
    if len(str(p)) > threshold:
        return Path(add_long_prefix(str(p)))
    return p


def utf16_len(value: str) -> int:
    """Windows filename limits count UTF-16 code units, not Python code points."""
    return len(value.encode("utf-16-le")) // 2


def truncate_utf16(value: str, limit: int) -> str:
    """Truncate to at most ``limit`` UTF-16 code units without splitting a
    surrogate pair; trailing spaces/dots are stripped afterwards."""
    if utf16_len(value) <= limit:
        out = value
    else:
        used = 0
        chars: list[str] = []
        for ch in value:
            n = utf16_len(ch)
            if used + n > limit:
                break
            chars.append(ch)
            used += n
        out = "".join(chars)
    return out.rstrip(" .")


def normalize_abs_path(value: str | Path) -> str:
    """Comparison key for an absolute/origin path (no filesystem resolution).

    Backslashes are unified to ``/``, ``\\\\?\\`` / ``\\\\?\\UNC\\`` prefixes
    are stripped, NFC + casefold are applied and trailing separators removed.
    The raw path must be stored separately (``path_raw``/``origin_path``) for
    opening files - this key is for identity only.
    """
    s = strip_long_prefix(str(value)).replace("\\", "/")
    s = unicodedata.normalize("NFC", s)
    # Preserve a leading UNC double slash while collapsing other duplicates.
    unc = s.startswith("//")
    rest = s[2:] if unc else s
    rest = re.sub(r"/+", "/", rest)
    while rest.startswith("/"):
        rest = rest[1:]
    s = ("//" if unc else "") + rest
    s = s.rstrip("/")
    if unc and s == "//":
        return "//"
    if not unc and s == "":
        return ""
    return s.casefold()


def _illegal_char(ch: str) -> bool:
    o = ord(ch)
    return o < 32 or o == 127 or ch in _ILLEGAL_CHARS


def _check_component(seg: str, original: str) -> str:
    seg = unicodedata.normalize("NFC", seg)
    if not seg:
        raise PathValidationError(f"empty path component in {original!r}")
    if any(_illegal_char(ch) for ch in seg):
        raise PathValidationError(f"illegal character in path {original!r}")
    # Windows trims trailing spaces and dots on every path component.
    seg = seg.rstrip(" .")
    if not seg or seg in (".", ".."):
        raise PathValidationError(f"invalid path component in {original!r}")
    if "/" in seg or "\\" in seg:
        raise PathValidationError(f"separator inside component in {original!r}")
    # Reserved device names are checked on the part before the first dot and
    # after trimming trailing spaces (CON.pdf / LPT9.tar.gz are reserved too).
    stem = seg.split(".", 1)[0].rstrip(" ").casefold()
    if stem in _RESERVED_NAMES:
        raise PathValidationError(
            f"reserved Windows device name {seg!r} in {original!r}")
    if utf16_len(seg) > MAX_FILENAME_UTF16:
        raise PathValidationError(
            f"path component exceeds {MAX_FILENAME_UTF16} UTF-16 code units: "
            f"{seg[:40]!r}...")
    return seg


def normalize_rel_path(value: str | Path, *, label: str = "path") -> str:
    """Validate + normalise one relative Windows path.

    Returns a POSIX ``/``-joined NFC string.  Raises :class:`PathValidationError`
    for absolute/UNC/drive paths, ``.``/``..``, empty components, control or
    illegal characters, trailing-dot/space-only components, reserved device
    names and over-long UTF-16 components.
    """
    if value is None:
        raise PathValidationError(f"{label} must not be empty")
    raw = str(value)
    if raw == "":
        raise PathValidationError(f"{label} must not be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PathValidationError(f"control character in {label}: {raw!r}")
    raw = unicodedata.normalize("NFC", raw)
    # Any drive/ADS colon (even after a relative prefix) is unsafe on Windows.
    if _DRIVE_RE.match(raw) or ":" in raw:
        raise PathValidationError(f"drive letter or ':' in {label}: {raw!r}")
    raw = raw.replace("\\", "/")
    if raw.startswith("/"):
        raise PathValidationError(
            f"absolute/UNC path not allowed as relative asset path: {raw!r}")
    if raw.endswith("/"):
        raise PathValidationError(f"trailing separator in {label}: {raw!r}")
    parts = raw.split("/")
    if any(p == "" for p in parts):
        raise PathValidationError(f"empty path component in {label}: {raw!r}")
    out = [_check_component(seg, raw) for seg in parts]
    return "/".join(out)


def path_key(value: str | Path) -> str:
    """Case-insensitive NFC key used for same-parent uniqueness checks.

    Callers pass an already normalised relative path (``normalize_rel_path``).
    Do not rely on SQLite ``NOCASE`` - it only folds ASCII.
    """
    return unicodedata.normalize("NFC", str(value)).casefold()


def normalize_key(value: str | Path, *, label: str = "path") -> tuple[str, str]:
    rel = normalize_rel_path(value, label=label)
    return rel, path_key(rel)


def check_path_collisions(paths, *, label: str = "paths") -> list[str]:
    """Normalise a series of relative paths and reject casefold/NFC collisions.

    Returns the normalised paths in input order.  The comparison is per
    relative path value; callers normally pass sibling names / image paths.
    """
    seen: dict[str, str] = {}
    out: list[str] = []
    for value in paths:
        rel = normalize_rel_path(value, label=label)
        key = path_key(rel)
        if key in seen and seen[key] != rel:
            raise PathCollisionError(
                f"{label}: {rel!r} collides with {seen[key]!r} on Windows "
                f"(path_key={key!r})")
        if key in seen:
            raise PathCollisionError(f"{label}: duplicate path {rel!r}")
        seen[key] = rel
        out.append(rel)
    return out


def ensure_within(root: Path | str, target: Path | str) -> Path:
    """Verify ``target`` stays strictly inside ``root`` (or equals it).

    Both sides are compared after stripping ``\\\\?\\`` prefixes and
    normalising separators/case.  Symlinks/junctions are resolved for this
    security guard only (never for stored path keys).  Returns the target as
    supplied so callers can keep their long-path form.
    """
    def canon(p: Path | str) -> str:
        s = strip_long_prefix(str(p))
        try:
            r = Path(s).resolve(strict=False)
        except OSError:
            r = Path(s)
        s = os.path.normcase(str(r)).replace("\\", "/").rstrip("/")
        return s.casefold()

    root_c = canon(root)
    target_c = canon(target)
    if not root_c:
        raise PathValidationError("empty root")
    if target_c == root_c or target_c.startswith(root_c + "/"):
        return Path(target)
    raise PathValidationError(f"path escapes root: {target}")


def safe_join(root: Path, rel_path: str) -> Path:
    """Join a validated relative path under ``root`` and enforce containment."""
    rel = normalize_rel_path(rel_path, label="relative path")
    target = Path(root).joinpath(*rel.split("/"))
    ensure_within(root, target)
    return maybe_long_path(target)


def make_long_if_needed(path: Path | str) -> Path:
    return maybe_long_path(path)
