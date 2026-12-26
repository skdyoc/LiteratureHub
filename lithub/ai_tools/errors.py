"""Error type shared by the AI tools registry/service/API layer."""
from __future__ import annotations

from typing import Any


class ToolError(Exception):
    """Structured tool/confirmation error mapped to the API error envelope."""

    def __init__(self, code: str, message: str, *, status_code: int = 400,
                 details: Any = None):
        super().__init__(message)
        self.code = str(code or "tool_error")
        self.message = str(message or "")
        self.status_code = int(status_code)
        self.details = details


__all__ = ["ToolError"]
