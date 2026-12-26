"""Version numbers (single source for the API/CLI/doctor)."""
from __future__ import annotations

from . import __version__ as PRODUCT_VERSION
from .config import CONFIG_SCHEMA_VERSION
from .db import SCHEMA_VERSION as DB_SCHEMA_VERSION

PRODUCT_NAME = "LiteratureHub"
#: REST API version exposed under /api/v1
API_VERSION = "1"
#: wire protocol revision for /api/v1/version
API_PROTOCOL_VERSION = "1"
#: config schema version
CONFIG_SCHEMA_VERSION = CONFIG_SCHEMA_VERSION
#: database schema version this build expects / migrates to
SCHEMA_VERSION = DB_SCHEMA_VERSION


def version_info() -> dict:
    return {
        "product": PRODUCT_VERSION,
        "api": API_VERSION,
        "schema": SCHEMA_VERSION,
        "config": CONFIG_SCHEMA_VERSION,
        "protocol": API_PROTOCOL_VERSION,
    }
