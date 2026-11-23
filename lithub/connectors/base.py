"""Connector base errors.

Rule (phase-01 requirement #7): a connector either really works with the
credentials the user configured, or raises NotConfigured with a precise
instruction. Mocking success is forbidden.
"""
from __future__ import annotations


class ConnectorError(Exception):
    """Base class for all connector failures."""


class NotConfigured(ConnectorError):
    """The connector's credentials/dependencies are absent; fix config first."""

    def __init__(self, what: str, how_to_fix: str):
        super().__init__(f"{what} is not configured. {how_to_fix}")
        self.what = what
        self.how_to_fix = how_to_fix


class RemoteError(ConnectorError):
    """The remote endpoint answered with an error."""


class PdfIncomplete(ConnectorError):
    """The LOCAL pdf is truncated — the service never gets a fair chance.

    Raised before uploading, so the user reads "re-download this paper"
    instead of the service's "parsing failed, please try again later",
    which no amount of retrying can fix.
    """

    def __init__(self, path, detail: str):
        super().__init__(
            f"local pdf is truncated ({detail}): {path} — re-download this "
            f"paper, then convert again")
        self.path = path
        self.detail = detail
