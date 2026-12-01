"""Schema version management."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from frameflow.infrastructure.logging import get_logger

from .schema import PHOTOS_INDEXES_SQL, PHOTOS_TABLE_COLUMNS, SCHEMA_VERSION

_logger = get_logger("frameflow.storage")

# The v5 -> v6 copy names every column, because a database that came from v4 has
# `available` last (added by ALTER TABLE), not in schema order.
_COPY_PHOTOS_SQL = """
INSERT INTO photos_new (
    id, library_id, source_path, content_hash, file_size, width, height, image_format,
    modified_at, available, created_at, updated_at
)
SELECT
    id, library_id, source_path, content_hash, file_size, width, height, image_format,
    modified_at, available, created_at, updated_at
FROM photos
"""


class MigrationError(Exception):
    """Raised when a migration step cannot be applied safely."""


def get_schema_version(connection: sqlite3.Connection) -> int:
    """Return the current schema version."""

    row = connection.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()

    return 0 if row is None else int(row[0])


def migrate(connection: sqlite3.Connection) -> None:
    """Apply any pending schema migrations, one version at a time.

    Before the first step runs, the database file is backed up (see backup_before_migration).
    Each step stamps its own version, so an interrupted chain resumes where it stopped.
    """

    version = get_schema_version(connection)
    if version not in _STEPS:
        return

    backup_before_migration(connection, version)
    while version in _STEPS:
        _STEPS[version](connection)
        version += 1
        _stamp(connection, version)
        connection.commit()
        _logger.info("Migrated database schema to v%d", version)


def backup_before_migration(connection: sqlite3.Connection, version: int) -> Path | None:
    """Copy the database to <database>.v<version>.bak before migrating it.

    Uses SQLite's online backup API, so the copy is consistent. An existing backup is never
    overwritten. Returns the backup path, or None for an in-memory database or when a backup
    already exists.
    """

    row = connection.execute("PRAGMA database_list").fetchone()
    database_file = str(row[2]) if row is not None else ""
    if not database_file:
        return None

    backup_path = Path(f"{database_file}.v{version}.bak")
    if backup_path.exists():
        _logger.warning("Backup already exists, not overwriting: %s", backup_path)
        return None

    target = sqlite3.connect(backup_path)
    try:
        connection.backup(target)
    finally:
        target.close()
    _logger.info("Backed up schema v%d database before migrating: %s", version, backup_path)
    return backup_path


def _add_available_column(connection: sqlite3.Connection) -> None:
    """v4 -> v5: track whether a photo's file was present in the last sync."""

    connection.execute("ALTER TABLE photos ADD COLUMN available INTEGER NOT NULL DEFAULT 1")


def _make_source_path_nullable(connection: sqlite3.Connection) -> None:
    """v5 -> v6: rebuild photos so source_path can be NULL for detached photos (ADR-0012).

    SQLite cannot drop NOT NULL in place. Foreign keys are switched off outside the
    transaction, because DROP TABLE photos with foreign keys on would cascade and delete
    photo_history. The rebuild keeps every row's id and the AUTOINCREMENT sequence, and
    aborts if PRAGMA foreign_key_check reports any row.
    """

    connection.commit()
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN")
        sequence = connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'photos'"
        ).fetchone()
        connection.execute(f"CREATE TABLE photos_new ({PHOTOS_TABLE_COLUMNS})")
        connection.execute(_COPY_PHOTOS_SQL)
        connection.execute("DROP TABLE photos")
        connection.execute("ALTER TABLE photos_new RENAME TO photos")
        for statement in PHOTOS_INDEXES_SQL.split(";"):
            if statement.strip():
                connection.execute(statement)
        if sequence is not None:
            _restore_sequence(connection, int(sequence[0]))

        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise MigrationError(f"foreign_key_check failed after rebuilding photos: {violations}")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _restore_sequence(connection: sqlite3.Connection, sequence: int) -> None:
    """Keep the AUTOINCREMENT sequence at least where it was, so ids are never reused."""

    rows = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = 'photos'").fetchall()
    highest = max([sequence, *(int(row[0]) for row in rows)])
    connection.execute("DELETE FROM sqlite_sequence WHERE name = 'photos'")
    connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('photos', ?)", (highest,))


# Each step upgrades the schema from the key version to the next one.
_STEPS: dict[int, Callable[[sqlite3.Connection], None]] = {
    4: _add_available_column,
    5: _make_source_path_nullable,
}


def _stamp(connection: sqlite3.Connection, version: int) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO schema_version (id, version) VALUES (1, ?)",
        (version,),
    )


def set_schema_version(connection: sqlite3.Connection) -> None:
    """Record the current schema version."""

    _stamp(connection, SCHEMA_VERSION)
