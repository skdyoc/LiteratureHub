"""Settings window service (registry snapshot / apply / reset)."""
from __future__ import annotations

from .. import settings as settings_mod


def snapshot(cfg) -> dict:
    return settings_mod.snapshot(cfg)


def apply(cfg, values: dict) -> dict:
    return settings_mod.apply(cfg, values)


def reset(cfg, keys: list[str]) -> dict:
    return settings_mod.reset(cfg, keys)
