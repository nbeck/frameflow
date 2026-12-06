"""SQLite database initialization."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from frameflow.infrastructure.logging import get_logger

from .migrations import migrate, set_schema_version
from .schema import SCHEMA_SQL, SCHEMA_VERSION

_logger = get_logger("frameflow.storage")


def initialize_database(path: Path) -> sqlite3.Connection:
    """Initialize and return a SQLite database connection."""

    path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute("PRAGMA foreign_keys = ON")
    # An existing database is migrated before SCHEMA_SQL runs: SCHEMA_SQL describes the
    # latest schema (for example an index on a column a step has yet to add), and the
    # pre-migration backup must hold the old schema only.
    if _has_schema(connection):
        migrate(connection)
    connection.executescript(SCHEMA_SQL)
    set_schema_version(connection)
    connection.commit()

    _logger.debug("Database ready at %s (schema v%d)", path, SCHEMA_VERSION)

    return connection


def _has_schema(connection: sqlite3.Connection) -> bool:
    """Return True if the database already has a schema_version table."""

    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    return row is not None
