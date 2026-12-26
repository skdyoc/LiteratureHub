"""Explicit schema migrations for LiteratureHub 2.0.

Importing this package has no side effects; call :func:`migrate_database`
explicitly (after a backup decision) to upgrade a v1 database.
"""
from __future__ import annotations

from .v1_to_v2 import (MigrationError, check_migration, create_v1_database,
                       migrate_database)

#: Friendly aliases for callers that read "migrate" rather than the explicit
#: function name; all point at the same backup-first implementation.
migrate = migrate_database
run_migration = migrate_database
migrate_v1_to_v2 = migrate_database

__all__ = ["MigrationError", "check_migration", "create_v1_database", "migrate_database",
           "migrate", "run_migration", "migrate_v1_to_v2", "SCHEMA_VERSION"]

SCHEMA_VERSION = 2
