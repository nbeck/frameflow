"""SQLite database initialization."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from frameflow.infrastructure.logging import get_logger

from .migrations import get_schema_version, migrate, set_schema_version
from .schema import SCHEMA_SQL, SCHEMA_VERSION
from .transactions import ServerConnection

_logger = get_logger("frameflow.storage")

# How long a connection waits for another connection's write lock before "database is
# locked". The server's connection and the reference sync worker's connection share it.
BUSY_TIMEOUT_SECONDS = 5.0


def initialize_database(path: Path) -> ServerConnection:
    """Initialize the database and return the server's connection to it."""

    path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(
        path,
        check_same_thread=False,
        timeout=BUSY_TIMEOUT_SECONDS,
        factory=ServerConnection,
    )
    connection.execute("PRAGMA foreign_keys = ON")
    # An existing database is migrated before SCHEMA_SQL runs: SCHEMA_SQL describes the
    # latest schema (for example an index on a column a step has yet to add), and the
    # pre-migration backup must hold the old schema only.
    if _has_schema(connection):
        migrate(connection)
    _enable_wal(connection)
    connection.executescript(SCHEMA_SQL)
    set_schema_version(connection)
    connection.commit()

    _logger.debug("Database ready at %s (schema v%d)", path, SCHEMA_VERSION)

    return connection


def _enable_wal(connection: sqlite3.Connection) -> None:
    """Switch the database file to WAL, so a reader never blocks a commit (ADR-0016).

    The mode is stored in the file: every later connection uses it, from any image. If it
    cannot be set (a filesystem without shared memory, or another process holds the file),
    FrameFlow runs in the mode the file has.
    """

    try:
        mode = str(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0])
    except sqlite3.OperationalError as exc:
        _logger.warning("Database journal mode: WAL could not be enabled (%s)", exc)
        return
    if mode == "wal":
        _logger.info("Database journal mode: wal")
    else:
        _logger.warning("Database journal mode: %s (WAL could not be enabled)", mode)


def write_probe_error(path: Path, timeout: float = 1.0) -> str | None:
    """Return None if the database can take a write now, else SQLite's error name.

    Takes and releases the write lock on a fresh connection, waiting at most about timeout
    seconds. It never uses the server's shared connection, which may be the stuck one, and
    never creates a missing file. Nothing is written.
    """

    try:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=rw", uri=True, timeout=timeout, isolation_level=None
        )
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return getattr(exc, "sqlite_errorname", type(exc).__name__)
    return None


def open_read_only(path: Path, timeout: float = 1.0) -> sqlite3.Connection:
    """Open a short-lived read-only connection. The caller closes it.

    For a page that must load while the server's shared connection is stuck: a blocked read
    raises after about timeout seconds, and a missing file is an error, never created.
    """

    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)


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
