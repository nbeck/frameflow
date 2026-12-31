"""Schema version management."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from frameflow.infrastructure.logging import get_logger

from .schema import (
    DEFAULT_LIBRARY_SQL,
    HISTORY_LOOKUP_INDEX_SQL,
    PHOTOS_PROVIDER_ASSET_INDEX_SQL,
    SCHEMA_VERSION,
)

_logger = get_logger("frameflow.storage")

# The photos columns as shipped at v6, frozen for the v5 -> v6 rebuild. PHOTOS_TABLE_COLUMNS
# has moved on (v7 and v8 append columns), and each step must build the schema of the
# version it stamps.
_V6_PHOTOS_COLUMNS = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id TEXT NOT NULL,
    source_path TEXT UNIQUE,
    content_hash TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    image_format TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
"""

# The photos indexes as shipped at v6, frozen for the v5 -> v6 rebuild. PHOTOS_INDEXES_SQL has
# moved on (v11 renames content_hash to photo_key), and the rebuilt table still has
# content_hash until the v11 step renames it.
_V6_PHOTOS_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_photos_library_id
ON photos(library_id);

CREATE INDEX IF NOT EXISTS idx_photos_content_hash
ON photos(content_hash);
"""

# The libraries, displays and apple_pause tables as shipped at v7, frozen for the v6 -> v7
# step. LIBRARIES_TABLES_SQL has moved on (v10 appends displays.token_ciphertext), and a v6
# database that got the newer table at v7 would fail the v10 ALTER with a duplicate column.
_V7_LIBRARIES_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS libraries (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('local', 'ck', 'ss')),
    link_token_enc TEXT,
    provider_state TEXT,
    status TEXT NOT NULL DEFAULT 'ok'
        CHECK (status IN ('ok', 'degraded', 'revoked', 'throttled')),
    status_detail TEXT,
    throttled_until TEXT,
    last_synced_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS displays (
    display_id TEXT NOT NULL PRIMARY KEY,
    library_id TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(library_id) REFERENCES libraries(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_displays_library_id
ON displays(library_id);

CREATE TABLE IF NOT EXISTS apple_pause (
    id INTEGER NOT NULL PRIMARY KEY CHECK (id = 1),
    paused_until TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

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

    write_backup(connection, backup_path)
    _logger.info("Backed up schema v%d database before migrating: %s", version, backup_path)
    return backup_path


def write_backup(connection: sqlite3.Connection, backup_path: Path) -> None:
    """Copy the database to backup_path as one self-contained file.

    A copy of a WAL database is itself marked WAL. Switching the copy to a rollback journal
    leaves no -wal file next to it that a restore could miss (ADR-0016).
    """

    target = sqlite3.connect(backup_path)
    try:
        connection.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    finally:
        target.close()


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
        connection.execute(f"CREATE TABLE photos_new ({_V6_PHOTOS_COLUMNS})")
        connection.execute(_COPY_PHOTOS_SQL)
        connection.execute("DROP TABLE photos")
        connection.execute("ALTER TABLE photos_new RENAME TO photos")
        _execute_statements(connection, _V6_PHOTOS_INDEXES_SQL)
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


def _add_libraries(connection: sqlite3.Connection) -> None:
    """v6 -> v7: libraries, displays, the Apple pause and photos.provider_asset_id (ADR-0014).

    Python's sqlite3 does not open a transaction before DDL, so the step opens one itself and
    leaves it open: migrate() stamps v7 and commits, so the step and its stamp land together
    and an interrupted step leaves the database at v6.
    """

    connection.commit()
    connection.execute("BEGIN")
    try:
        _execute_statements(connection, _V7_LIBRARIES_TABLES_SQL)
        connection.execute("ALTER TABLE photos ADD COLUMN provider_asset_id TEXT")
        connection.execute(PHOTOS_PROVIDER_ASSET_INDEX_SQL)
        connection.execute(DEFAULT_LIBRARY_SQL)
    except BaseException:
        connection.rollback()
        raise


def _add_change_detection_columns(connection: sqlite3.Connection) -> None:
    """v7 -> v8: photos.rendition_checksum and photos.change_tag for reference sync (ADR-0013).

    Both are NULL for every existing row. Like the v7 step, the step leaves its transaction
    open so migrate() stamps v8 in the same commit.
    """

    connection.commit()
    connection.execute("BEGIN")
    try:
        connection.execute("ALTER TABLE photos ADD COLUMN rendition_checksum TEXT")
        connection.execute("ALTER TABLE photos ADD COLUMN change_tag TEXT")
    except BaseException:
        connection.rollback()
        raise


def _add_history_lookup_index(connection: sqlite3.Connection) -> None:
    """v8 -> v9: index history by (client_name, photo_id, displayed_at) for selection (#163).

    The new index replaces idx_photo_history_client_name, whose single column it leads with.
    Like the v7 and v8 steps, the step leaves its transaction open so migrate() stamps v9 in
    the same commit.
    """

    connection.commit()
    connection.execute("BEGIN")
    try:
        connection.execute(HISTORY_LOOKUP_INDEX_SQL)
        connection.execute("DROP INDEX IF EXISTS idx_photo_history_client_name")
    except BaseException:
        connection.rollback()
        raise


def _add_display_token_ciphertext(connection: sqlite3.Connection) -> None:
    """v9 -> v10: displays.token_ciphertext, the display URL stored encrypted (ADR-0015).

    NULL for every existing display ("URL not stored"); each still authenticates by its
    token_sha256. Like the v7 to v9 steps, the step leaves its transaction open so migrate()
    stamps v10 in the same commit.
    """

    connection.commit()
    connection.execute("BEGIN")
    try:
        connection.execute("ALTER TABLE displays ADD COLUMN token_ciphertext TEXT")
    except BaseException:
        connection.rollback()
        raise


def _rename_content_hash_to_photo_key(connection: sqlite3.Connection) -> None:
    """v10 -> v11: rename photos.content_hash to photo_key (#146, ADR-0013).

    Reference rows store their provider-scoped Photo.id in this column, so content_hash
    misnamed it. SQLite (3.25 or later, legacy_alter_table off) rewrites photo_history's
    foreign key to the new name. SQLite has no RENAME INDEX, so the plain index is dropped and
    created under the new name. The step aborts if the foreign key did not follow or
    foreign_key_check reports any row. Like the v7 to v10 steps, it leaves its transaction
    open so migrate() stamps v11 in the same commit.
    """

    connection.commit()
    connection.execute("BEGIN")
    try:
        connection.execute("ALTER TABLE photos RENAME COLUMN content_hash TO photo_key")
        connection.execute("DROP INDEX IF EXISTS idx_photos_content_hash")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_photos_photo_key ON photos(photo_key)")

        foreign_keys = connection.execute("PRAGMA foreign_key_list(photo_history)").fetchall()
        targets = [(str(row[2]), str(row[3]), str(row[4])) for row in foreign_keys]
        if targets != [("photos", "photo_id", "photo_key")]:
            raise MigrationError(
                f"photo_history foreign key did not follow the rename to photo_key: {targets}"
            )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise MigrationError(f"foreign_key_check failed after renaming photo_key: {violations}")
    except BaseException:
        connection.rollback()
        raise


def _execute_statements(connection: sqlite3.Connection, script: str) -> None:
    """Run each statement of a script without executescript, which would commit first."""

    for statement in script.split(";"):
        if statement.strip():
            connection.execute(statement)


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
    6: _add_libraries,
    7: _add_change_detection_columns,
    8: _add_history_lookup_index,
    9: _add_display_token_ciphertext,
    10: _rename_content_hash_to_photo_key,
}


def _stamp(connection: sqlite3.Connection, version: int) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO schema_version (id, version) VALUES (1, ?)",
        (version,),
    )


def set_schema_version(connection: sqlite3.Connection) -> None:
    """Record the current schema version."""

    _stamp(connection, SCHEMA_VERSION)
