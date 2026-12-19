"""Configuration loading for LiteratureHub.

No secrets are ever stored in code or in the committed example config.
External services read their credentials from optional files under secrets/
(the user creates them); when absent, connectors raise NotConfigured.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

#: where the CODE lives. Inside a frozen exe (PyInstaller) this is the bundle
#: (sys._MEIPASS): read-only, and deleted again on exit in one-file mode.
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def frozen() -> bool:
    """True when running from a PyInstaller build instead of from source."""
    return bool(getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None))


def default_root() -> Path:
    """Where the user's config/, data/ and secrets/ live.

    From source that is the project folder (PACKAGE_ROOT). A frozen exe must
    never write into its own bundle, so there it is the folder holding the
    exe - which also keeps an install self-contained and copyable."""
    if frozen():
        return Path(sys.executable).resolve().parent
    return PACKAGE_ROOT


def web_dir() -> Path:
    """The static frontend. It is program code, not user data: always looked
    up next to the Python package, never under the (user-writable) data root."""
    return PACKAGE_ROOT / "web"


DEFAULTS: dict[str, Any] = {
    "app": {"host": "127.0.0.1", "port": 8765, "open_browser": False,
              # copy = auto-copy PDF/MD/images to data/library/ on
              # import (originals untouched); reference = index only
              "manage_files": "copy",
              # 启动后打开哪个界面:app = 桌面 app 窗口(lithub/app/),browser = 浏览器页面
              "ui": "app",
              # 「打开PDF」:builtin = app 内置阅读器,system = 系统默认程序
              "pdf_reader": "builtin"},
    "database": {"path": "data/library.db"},
    "import_defaults": {"enrich": True},
    # 获取链路(lithub/acquire/):页面上「获取链路」下拉框的默认值
    "acquire": {
        "default_chain": "multisource",          # 用户没选过时先走哪条
        "fallback": True,                        # 第一条失败后自动换下一条
        "extensions_dir": "extensions/acquire",  # 数据根下的热插拔链路目录
    },
    # first-run bootstrap (start.bat -> scripts/first_run.py): when the db is
    # empty and this dir exists, it is imported once, non-destructively
    "library": {"default_root": None},
    # Absolute paths recorded by the importer are resolved through this map at
    # serving time, so a library built inside one machine/root still works when
    # the job folder is copied or remapped on another machine.
    "path_map": {},
    "connectors": {
        "elsevier": {"api_key_file": "secrets/elsevier_api_key.txt"},
        "mineru": {"token_file": "secrets/mineru_token.txt", "endpoint": "https://mineru.net/api/v4"},
        "unpaywall": {"email_file": "secrets/unpaywall_email.txt"},
        # 多源下载链路的最后一步(开放获取拿不到时)。是否使用由使用者自行判断;
        # 关掉后链路如实报告「Sci-Hub 已关闭」,不假装成功。
        "scihub": {"enabled": True, "max_retries": 2},
        "openalex": {"mailto": None},
        "crossref": {"mailto": None},
        "ai": {
            "provider": "openai",   # openai | ollama(local, keyless)
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key_file": "secrets/ai_api_key.txt",
            "model": "glm-4-flash",
            "confidence": 0.6,
        },
        "cdp": {
            "chrome_path": None,
            "user_data_dir": "data/chrome-profile",
            "debug_port": 9222,
            # 人工标记为“拿不到 PDF”的出版商域名(落地 host 后缀匹配)。
            # 命中后不下载、不记为 unsupported_publisher，批次记 publisher_blocked。
            "unobtainable_domains": [],
            # DOI 前缀 -> 站点 URL 模板({doi})。用于 DOI 记录损坏但站点可用的期刊。
            "doi_url_overrides": {},
            # 首访出版商域名时是否暂停等人工确认。true=旧的 phase-8 行为;
            # false=不拦首访,仅在真正检测到人机验证时暂停(2026-11-09)。
            "domain_gate": True,
        },
    },
}


class Config:
    def __init__(self, data: dict[str, Any], root: Path):
        self._data = data
        self.root = root

    @classmethod
    def load(cls, root: Path | None = None) -> "Config":
        root = (root or default_root()).resolve()
        local = root / "config" / "config.local.json"
        if not local.is_file():
            _ensure_local_from_example(root, local)
        return cls(_merged(root), root)

    def reload(self) -> None:
        """Re-read config.local.json (the page's 「设置」 window called 应用 / 保存).

        The whole dict is replaced - never edited in place: nested dicts that the
        local file does not mention are the very same objects as config.DEFAULTS,
        so editing one of them here would change the global defaults for everyone."""
        self._data = _merged(self.root)

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def db_path(self) -> Path:
        p = Path(self.get("database.path", "data/library.db"))
        return p if p.is_absolute() else self.root / p

    def resolve_data_path(self, p: str | Path) -> Path:
        """Resolve a relative data dir (e.g. secrets/...) against package root."""
        p = Path(p)
        return p if p.is_absolute() else self.root / p

    def map_path(self, path: str | Path) -> Path:
        """Apply path_map aliases to a stored absolute path.

        Matching is case-insensitive and tolerant of slash/backslash and
        mapped-drive vs UNC forms: the delivered library may carry paths like
        F:\\... as well as \\\\server\\share\\... for the same location.
        Long-path rows carry a \\\\?\\ prefix; it is stripped for matching and
        re-applied afterwards so the mapped path stays MAX_PATH-proof.
        """
        p = str(Path(path))  # normalizes separators to the platform form
        had_lp = p.startswith("\\\\?\\")
        if had_lp:
            p = p[4:]
        for old, new in (self.get("path_map", {}) or {}).items():
            o = str(Path(old))
            if p.lower().startswith(o.lower()):
                rest = p[len(o):].lstrip("\\/")
                mapped = Path(str(new)).joinpath(rest) if rest else Path(str(new))
                return Path("\\\\?\\" + str(mapped)) if had_lp else mapped
        return Path(("\\\\?\\" + p) if had_lp else p)


def _merged(root: Path) -> dict[str, Any]:
    """DEFAULTS deep-merged with the local config file (when there is one)."""
    merged = _deep_merge(DEFAULTS, {})
    local = root / "config" / "config.local.json"
    if local.is_file():
        merged = _deep_merge(merged, json.loads(local.read_text(encoding="utf-8")))
    return merged


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _ensure_local_from_example(root: Path, local: Path) -> None:
    """Out-of-box (phase-4 rework): with no config.local.json the DEFAULTS
    path_map is empty, so library paths recorded on another machine (e.g.
    X:\\old-machine\\papers) resolve to nothing and PDF/MD routes answer 410.
    Bootstrap a local config from the shipped example (which carries the
    host-side path mappings) on first load - server or first_run alike."""
    example = root / "config" / "config.example.json"
    if frozen() and not example.is_file():
        # a frozen exe carries the template inside its bundle, not next to itself
        example = PACKAGE_ROOT / "config" / "config.example.json"
    try:
        if example.is_file():
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        pass  # read-only media: fall through, raw-path fallback still applies
