"""Schema migrations: the v4 -> v5 -> v6 chain, the v6 photos rebuild, and the backup."""

import sqlite3
from pathlib import Path

import pytest

from frameflow.storage import get_schema_version, initialize_database, migrations
from frameflow.storage.migrations import MigrationError, migrate

pytestmark = pytest.mark.unit

# The schema as shipped at v5 (before ADR-0012), verbatim.
_V5_SCHEMA = """
CREATE TABLE schema_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL
);
CREATE TABLE photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id TEXT NOT NULL,
    source_path TEXT NOT NULL UNIQUE,
    content_hash TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    image_format TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE photo_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id TEXT NOT NULL,
    displayed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    client_name TEXT NOT NULL,
    FOREIGN KEY(photo_id) REFERENCES photos(content_hash) ON DELETE CASCADE
);
CREATE INDEX idx_photos_library_id ON photos(library_id);
CREATE INDEX idx_photos_content_hash ON photos(content_hash);
CREATE INDEX idx_photo_history_photo_id ON photo_history(photo_id);
CREATE INDEX idx_photo_history_client_name ON photo_history(client_name);
CREATE INDEX idx_photo_history_displayed_at ON photo_history(displayed_at);
"""

# v4: the same, without photos.available.
_V4_SCHEMA = _V5_SCHEMA.replace("    available INTEGER NOT NULL DEFAULT 1,\n", "")


def _create(path: Path, schema: str, version: int, photos: int = 4) -> None:
    """Create a database at an old schema version with photos and display history.

    The highest-id photo is deleted afterwards, so the AUTOINCREMENT sequence is ahead of
    MAX(id). Every remaining photo has two history rows.
    """

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(schema)
    connection.execute("INSERT INTO schema_version (id, version) VALUES (1, ?)", (version,))
    for n in range(1, photos + 1):
        connection.execute(
            "INSERT INTO photos (library_id, source_path, content_hash, file_size, width,"
            " height, image_format, modified_at) VALUES ('default', ?, ?, 1, 2, 3, 'JPEG', '')",
            (f"/lib/{n}.jpg", f"hash-{n}"),
        )
        for client in ("kitchen", "hall"):
            connection.execute(
                "INSERT INTO photo_history (photo_id, client_name) VALUES (?, ?)",
                (f"hash-{n}", client),
            )
    connection.execute("DELETE FROM photos WHERE id = ?", (photos,))
    connection.commit()
    connection.close()


def _snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    return {
        "photos": connection.execute(
            "SELECT id, library_id, source_path, content_hash, file_size, width, height,"
            " image_format, modified_at, available FROM photos ORDER BY id"
        ).fetchall(),
        "history": connection.execute(
            "SELECT id, photo_id, displayed_at, client_name FROM photo_history ORDER BY id"
        ).fetchall(),
    }


def _shape(connection: sqlite3.Connection) -> dict[str, object]:
    """Columns and indexes of every table, for comparing two databases."""

    shape: dict[str, object] = {}
    for table in ("schema_version", "photos", "photo_history"):
        shape[f"{table} columns"] = connection.execute(f"PRAGMA table_info({table})").fetchall()
        indexes = sorted(connection.execute(f"PRAGMA index_list({table})").fetchall())
        shape[f"{table} indexes"] = [
            (index[1:], connection.execute(f"PRAGMA index_info({index[1]})").fetchall())
            for index in indexes
        ]
    return shape


@pytest.mark.parametrize(("schema", "version"), [(_V5_SCHEMA, 5), (_V4_SCHEMA, 4)])
def test_migration_keeps_every_photo_id_and_history_row(
    tmp_path: Path, schema: str, version: int
) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, schema, version)
    before = sqlite3.connect(path)
    photos_before = before.execute(
        "SELECT id, source_path, content_hash FROM photos ORDER BY id"
    ).fetchall()
    history_before = before.execute(
        "SELECT id, photo_id, displayed_at, client_name FROM photo_history ORDER BY id"
    ).fetchall()
    before.close()

    connection = initialize_database(path)
    try:
        after = _snapshot(connection)
        assert get_schema_version(connection) == 6
        assert [(row[0], row[2], row[3]) for row in after["photos"]] == photos_before
        assert len(after["photos"]) == 3
        assert all(row[9] == 1 for row in after["photos"])
        assert after["history"] == history_before
        assert len(after["history"]) == 6
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
    finally:
        connection.close()


def test_migration_makes_source_path_nullable_and_still_unique(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5)

    connection = initialize_database(path)
    try:
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(photos)")}
        assert columns["source_path"][3] == 0  # notnull
        connection.execute("UPDATE photos SET source_path = NULL WHERE id IN (1, 2)")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE photos SET source_path = '/lib/3.jpg' WHERE id = 1")
        connection.rollback()
    finally:
        connection.close()


def test_migration_keeps_autoincrement_sequence(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5)  # ids 1-3 remain; 4 was used and deleted

    connection = initialize_database(path)
    try:
        assert connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'photos'"
        ).fetchone() == (4,)
        connection.execute(
            "INSERT INTO photos (library_id, source_path, content_hash, file_size, width,"
            " height, image_format, modified_at) VALUES ('default', '/lib/new.jpg', 'new',"
            " 1, 1, 1, 'JPEG', '')"
        )
        assert connection.execute(
            "SELECT id FROM photos WHERE content_hash = 'new'"
        ).fetchone() == (5,)
    finally:
        connection.close()


def test_migration_keeps_sequence_when_every_photo_was_deleted(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5, photos=1)  # the only photo is deleted

    connection = initialize_database(path)
    try:
        assert connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'photos'"
        ).fetchone() == (1,)
    finally:
        connection.close()


@pytest.mark.parametrize(("schema", "version"), [(_V5_SCHEMA, 5), (_V4_SCHEMA, 4)])
def test_fresh_database_matches_migrated_database(
    tmp_path: Path, schema: str, version: int
) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create(migrated_path, schema, version)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 6
    finally:
        migrated.close()
        fresh.close()


def test_each_step_stamps_its_own_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V4_SCHEMA, 4)

    def fail(connection: sqlite3.Connection) -> None:
        raise MigrationError("stop after v5")

    monkeypatch.setitem(migrations._STEPS, 5, fail)
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(MigrationError):
            migrate(connection)
        # The v4 -> v5 step ran and stamped 5, not the latest SCHEMA_VERSION.
        assert get_schema_version(connection) == 5
        columns = {row[1] for row in connection.execute("PRAGMA table_info(photos)")}
        assert "available" in columns
    finally:
        connection.close()

    monkeypatch.undo()
    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 6
    finally:
        connection.close()


def test_rebuild_aborts_on_foreign_key_violation_and_leaves_v5_intact(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5)
    setup = sqlite3.connect(path)  # foreign keys off: plant an orphan history row
    setup.execute("INSERT INTO photo_history (photo_id, client_name) VALUES ('gone', 'kitchen')")
    setup.commit()
    setup.close()

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(MigrationError, match="foreign_key_check"):
            migrate(connection)
        assert get_schema_version(connection) == 5
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(photos)")}
        assert columns["source_path"][3] == 1  # still NOT NULL: the rebuild rolled back
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert "photos_new" not in tables
        assert connection.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (7,)
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
    finally:
        connection.close()


def test_backup_is_written_before_migrating(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5)

    initialize_database(path).close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v5.bak")
    try:
        assert get_schema_version(backup) == 5
        columns = {row[1]: row for row in backup.execute("PRAGMA table_info(photos)")}
        assert columns["source_path"][3] == 1
        assert backup.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (6,)
    finally:
        backup.close()


def test_existing_backup_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V5_SCHEMA, 5)
    backup = tmp_path / "frameflow.db.v5.bak"
    backup.write_bytes(b"earlier backup")

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 6
    finally:
        connection.close()

    assert backup.read_bytes() == b"earlier backup"


def test_no_backup_when_no_migration_runs(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"

    initialize_database(path).close()  # fresh database: created at v6
    initialize_database(path).close()  # already at v6

    assert sorted(p.name for p in tmp_path.iterdir()) == ["frameflow.db"]


def test_in_memory_database_migrates_without_backup() -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(_V5_SCHEMA)
    connection.execute("INSERT INTO schema_version (id, version) VALUES (1, 5)")
    connection.commit()

    migrate(connection)

    assert get_schema_version(connection) == 6
    connection.close()
