"""SQLite database initialization."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from frameflow.infrastructure.logging import get_logger

from .migrations import get_schema_version, migrate, set_schema_version
from .schema import SCHEMA_SQL, SCHEMA_VERSION

_logger = get_logger("frameflow.storage")

# How long a connection waits for another connection's write lock before "database is
# locked". The server's connection and the reference sync worker's connection share it.
BUSY_TIMEOUT_SECONDS = 5.0


def initialize_database(path: Path) -> sqlite3.Connection:
    """Initialize and return a SQLite database connection."""

    path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(path, check_same_thread=False, timeout=BUSY_TIMEOUT_SECONDS)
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


class DatabaseUnavailableError(Exception):
    """The database is missing or at another schema version. The message names the path."""


def open_existing(path: Path, timeout: float = 10.0) -> sqlite3.Connection:
    """Open an existing database for the operator CLI, without creating or migrating it.

    Raises DatabaseUnavailableError if the file is missing or its schema version is not
    SCHEMA_VERSION: a CLI must never migrate a live server's database.
    """

    if not path.is_file():
        raise DatabaseUnavailableError(f"database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=rw"
    connection = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        version = get_schema_version(connection) if _has_schema(connection) else 0
    except sqlite3.DatabaseError:
        connection.close()
        raise DatabaseUnavailableError(f"database could not be read: {path}") from None
    if version != SCHEMA_VERSION:
        connection.close()
        raise DatabaseUnavailableError(
            f"database schema v{version} does not match this FrameFlow (v{SCHEMA_VERSION}); "
            "start the server once to migrate"
        )
    return connection


def _has_schema(connection: sqlite3.Connection) -> bool:
    """Return True if the database already has a schema_version table."""

    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    return row is not None
