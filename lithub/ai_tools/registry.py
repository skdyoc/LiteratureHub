"""AI tool registry (2.0-b2).

Every tool is a fixed built-in entry: there is deliberately **no** hot-plug
loading of arbitrary Python files here (unlike acquire chains) - AI tools
have write side effects and must stay a reviewed, auditable allow-list.

Each :class:`ToolSpec` carries:
- JSON input/output schemas (``additionalProperties: false`` on objects);
- read-only / mutating / destructive flags;
- whether confirmation is required for mutating use;
- idempotency, cancellation, side-effect and external-source metadata;
- an explicit timeout and output character budget.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


@dataclass(frozen=True, eq=False)
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict
    output_schema: dict = field(default_factory=dict)
    read_only: bool = True
    destructive: bool = False
    requires_confirmation: bool = False
    cancellable: bool = False
    idempotency: str = "optional"
    side_effects: tuple[str, ...] = ()
    external_sources: tuple[str, ...] = ()
    batch_allowed: bool = True
    timeout_s: float = 60.0
    max_output_chars: int = 20_000
    handler: Callable[..., dict] | None = field(default=None, repr=False,
                                                 compare=False)

    @property
    def mutating(self) -> bool:
        return not self.read_only

    @property
    def scopes(self) -> tuple[str, ...]:
        return ("tools:read",) if self.read_only else ("tools:write",)


@dataclass
class ToolContext:
    """Runtime handle passed to a tool handler (never serialized)."""

    ctx: Any
    cfg: Any
    db: Any
    manager: Any
    principal: dict
    request_id: str | None = None


_TOOLS: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> ToolSpec:
    if not _NAME_RE.match(spec.name or ""):
        raise ValueError(f"invalid tool name: {spec.name!r}")
    if spec.name in _TOOLS:
        raise ValueError(f"duplicate tool name: {spec.name}")
    if not isinstance(spec.input_schema, dict) or \
            spec.input_schema.get("type") != "object":
        raise ValueError(f"tool {spec.name} input_schema must be an object schema")
    if not isinstance(spec.output_schema, dict):
        raise ValueError(f"tool {spec.name} output_schema must be a dict")
    _TOOLS[spec.name] = spec
    return spec


def get(name: str) -> ToolSpec | None:
    return _TOOLS.get(str(name))


def all_tools() -> list[ToolSpec]:
    return list(_TOOLS.values())


def names() -> list[str]:
    return list(_TOOLS.keys())


def describe(spec: ToolSpec) -> dict:
    return {
        "name": spec.name,
        "title": spec.title,
        "description": spec.description,
        "input_schema": spec.input_schema,
        "output_schema": spec.output_schema,
        "read_only": spec.read_only,
        "mutating": spec.mutating,
        "destructive": spec.destructive,
        "requires_confirmation": bool(spec.requires_confirmation or spec.mutating),
        "confirmation_required": bool(spec.requires_confirmation or spec.mutating),
        "scopes": list(spec.scopes),
        "idempotency": spec.idempotency,
        "idempotent": spec.idempotency != "none",
        "cancellable": spec.cancellable,
        "side_effects": list(spec.side_effects),
        "external_sources": list(spec.external_sources),
        "batch_allowed": spec.batch_allowed,
        "timeout_s": spec.timeout_s,
        "max_output_chars": spec.max_output_chars,
    }


def clear_for_tests() -> None:
    _TOOLS.clear()
