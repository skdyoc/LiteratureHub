"""API credential scopes and helpers."""
from __future__ import annotations

from typing import Any

READ = "read"
TOOLS_READ = "tools:read"
TOOLS_WRITE = "tools:write"
TOOLS_CONFIRM = "tools:confirm"
ADMIN = "admin"

#: Every scope the server understands (2.0-b1; tools:* are used by 2.0-b2).
ALL_SCOPES: tuple[str, ...] = (READ, TOOLS_READ, TOOLS_WRITE, TOOLS_CONFIRM, ADMIN)

#: Scopes granted to owner credentials (desktop_owner / cli_owner).
OWNER_SCOPES: tuple[str, ...] = ALL_SCOPES

CREDENTIAL_TYPES = ("desktop_owner", "cli_owner", "external_client")
OWNER_TYPES = ("desktop_owner", "cli_owner")


def normalize_scopes(scopes: Any, *, default: tuple[str, ...] = ()) -> list[str]:
    """Validate/deduplicate a scope list; raises ValueError on unknown scopes."""
    if scopes is None:
        scopes = list(default)
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.replace(",", " ").split() if s.strip()]
    if not isinstance(scopes, (list, tuple)):
        raise ValueError("scopes must be a list of strings")
    out: list[str] = []
    for s in scopes:
        if not isinstance(s, str) or not s.strip():
            raise ValueError(f"invalid scope: {s!r}")
        name = s.strip()
        if name not in ALL_SCOPES:
            raise ValueError(
                f"unknown scope {name!r}; allowed: {', '.join(ALL_SCOPES)}")
        if name not in out:
            out.append(name)
    return out


def has_scope(principal: dict | None, scope: str) -> bool:
    if not principal:
        return False
    return scope in (principal.get("scopes") or [])
