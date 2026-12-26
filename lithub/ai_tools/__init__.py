"""Built-in AI tool layer: fixed registry, JSON schemas, policy and
three-phase confirmation (preview -> confirm -> execute)."""
from __future__ import annotations

from .errors import ToolError
from .registry import (ToolContext, ToolSpec, all_tools, describe, get, names,
                       register)
from . import tools as _tools  # noqa: F401  (registers the 14 built-in tools)
from . import service

__all__ = [
    "ToolError", "ToolContext", "ToolSpec", "all_tools", "describe", "get",
    "names", "register", "service",
]
