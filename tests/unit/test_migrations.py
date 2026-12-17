"""Schema migrations: the v4 -> v11 chain, the v6 photos rebuild, the v7 libraries step, the
v8 change-detection columns, the v9 history lookup index, the v10 display ciphertext column,
the v11 content_hash -> photo_key rename, and the backup."""

import sqlite3
from pathlib import Path
from typing import Any, cast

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

# v6 (ADR-0012): source_path became nullable; nothing else changed.
_V6_SCHEMA = _V5_SCHEMA.replace("source_path TEXT NOT NULL UNIQUE", "source_path TEXT UNIQUE")

_OLD_SCHEMAS = [(_V6_SCHEMA, 6), (_V5_SCHEMA, 5), (_V4_SCHEMA, 4)]

_V7_TABLES = {"libraries", "displays", "apple_pause"}

_V8_COLUMNS = {"rendition_checksum", "change_tag"}

_V9_INDEX = "idx_photo_history_client_photo_time"
_V8_HISTORY_INDEX = "idx_photo_history_client_name"


def _create_v7(path: Path) -> None:
    """Create a v7 database: a v6 file (see _create) migrated with only the steps up to v7."""

    _create(path, _V6_SCHEMA, 6)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.delitem(migrations._STEPS, 7)
            migrate(connection)
        assert get_schema_version(connection) == 7
    finally:
        connection.close()


def _create_v8(path: Path) -> None:
    """Create a v8 database: a v6 file (see _create) migrated with only the steps up to v8."""

    _create(path, _V6_SCHEMA, 6)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.delitem(migrations._STEPS, 8)
            migrate(connection)
        assert get_schema_version(connection) == 8
    finally:
        connection.close()


def _create_v9(path: Path) -> None:
    """Create a v9 database: a v6 file (see _create) migrated with only the steps up to v9."""

    _create(path, _V6_SCHEMA, 6)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.delitem(migrations._STEPS, 9)
            migrate(connection)
        assert get_schema_version(connection) == 9
        connection.execute(
            "INSERT INTO libraries (id, name, provider) VALUES ('smiths', 'Smiths', 'ck')"
        )
        connection.execute(
            "INSERT INTO displays (display_id, library_id, token_sha256)"
            " VALUES ('smiths-kitchen', 'smiths', ?)",
            ("a" * 64,),
        )
        connection.commit()
    finally:
        connection.close()


def _display_columns(connection: sqlite3.Connection) -> list[str]:
    return [str(row[1]) for row in connection.execute("PRAGMA table_info(displays)")]


def _history_indexes(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA index_list(photo_history)")}


def _photo_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(photos)")}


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
    if version >= 6 and photos > 1:
        # A detached photo (ADR-0012): no path, unavailable, history kept.
        connection.execute("UPDATE photos SET source_path = NULL, available = 0 WHERE id = 1")
    connection.commit()
    connection.close()


def _snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    """Photos and history; Photo.id is read from content_hash before v11, photo_key after."""

    key = "photo_key" if "photo_key" in _photo_columns(connection) else "content_hash"
    return {
        "photos": connection.execute(
            f"SELECT id, library_id, source_path, {key}, file_size, width, height,"  # noqa: S608 (test column name)
            " image_format, modified_at, available FROM photos ORDER BY id"
        ).fetchall(),
        "history": connection.execute(
            "SELECT id, photo_id, displayed_at, client_name FROM photo_history ORDER BY id"
        ).fetchall(),
    }


def _tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {str(row[0]) for row in rows.fetchall()}


def _shape(connection: sqlite3.Connection) -> dict[str, object]:
    """Columns, indexes and foreign keys of every table, for comparing two databases.

    PRAGMA index_list only flags a partial index, so each named index's SQL is compared too:
    it holds the WHERE clause. Table SQL is not compared, because ALTER TABLE ADD COLUMN
    rewrites it differently from a fresh CREATE TABLE; PRAGMA table_info covers the columns.
    """

    shape: dict[str, object] = {}
    tables = (
        "schema_version",
        "photos",
        "photo_history",
        "libraries",
        "displays",
        "apple_pause",
    )
    for table in tables:
        shape[f"{table} columns"] = connection.execute(f"PRAGMA table_info({table})").fetchall()
        indexes = sorted(
            connection.execute(f"PRAGMA index_list({table})").fetchall(), key=lambda row: row[1]
        )
        shape[f"{table} indexes"] = [
            (index[1:], connection.execute(f"PRAGMA index_info({index[1]})").fetchall())
            for index in indexes
        ]
        shape[f"{table} foreign keys"] = connection.execute(
            f"PRAGMA foreign_key_list({table})"
        ).fetchall()
    # Whitespace is normalized: older schemas wrote the same index on one line.
    shape["index sql"] = [
        (name, table, " ".join(str(sql).split()))
        for name, table, sql in connection.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master"
            " WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"
        )
    ]
    shape["tables"] = sorted(_tables(connection) - {"sqlite_sequence"})
    return shape


@pytest.mark.parametrize(("schema", "version"), _OLD_SCHEMAS)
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
        assert get_schema_version(connection) == 11
        assert [(row[0], row[2], row[3]) for row in after["photos"]] == photos_before
        assert len(after["photos"]) == 3
        assert all(row[9] == (0 if row[2] is None else 1) for row in after["photos"])
        assert connection.execute(
            "SELECT COUNT(*) FROM photos WHERE provider_asset_id IS NOT NULL"
        ).fetchone() == (0,)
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
            "INSERT INTO photos (library_id, source_path, photo_key, file_size, width,"
            " height, image_format, modified_at) VALUES ('default', '/lib/new.jpg', 'new',"
            " 1, 1, 1, 'JPEG', '')"
        )
        assert connection.execute("SELECT id FROM photos WHERE photo_key = 'new'").fetchone() == (
            5,
        )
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


@pytest.mark.parametrize(("schema", "version"), _OLD_SCHEMAS)
def test_fresh_database_matches_migrated_database(
    tmp_path: Path, schema: str, version: int
) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create(migrated_path, schema, version)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 11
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
        assert get_schema_version(connection) == 11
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
        assert get_schema_version(connection) == 11
    finally:
        connection.close()

    assert backup.read_bytes() == b"earlier backup"


def test_no_backup_when_no_migration_runs(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"

    initialize_database(path).close()  # fresh database: created at v8
    initialize_database(path).close()  # already at v8

    assert sorted(p.name for p in tmp_path.iterdir()) == ["frameflow.db"]


def test_in_memory_database_migrates_without_backup() -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(_V5_SCHEMA)
    connection.execute("INSERT INTO schema_version (id, version) VALUES (1, 5)")
    connection.commit()

    migrate(connection)

    assert get_schema_version(connection) == 11
    connection.close()


def _default_libraries(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return connection.execute(
        "SELECT id, name, provider, status, link_token_enc FROM libraries"
    ).fetchall()


def test_startup_migrates_v6_file_to_latest(tmp_path: Path) -> None:
    """The real startup path: initialize_database on a v6 file with a detached photo.

    Before v7, initialize_database ran SCHEMA_SQL before migrating. With the v7 index on
    photos.provider_asset_id that would fail on a v6 file, and the backup would hold the new
    tables. Only this path shows it.
    """

    path = tmp_path / "frameflow.db"
    _create(path, _V6_SCHEMA, 6)
    before = sqlite3.connect(path)
    snapshot_before = _snapshot(before)
    before.close()
    assert any(row[2] is None for row in snapshot_before["photos"])  # the detached row

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert _snapshot(connection) == snapshot_before
        assert len(snapshot_before["history"]) == 6
        assert _default_libraries(connection) == [("default", "Default", "local", "ok", None)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v6.bak")
    try:
        assert get_schema_version(backup) == 6
        assert not _V7_TABLES & _tables(backup)
        columns = {row[1] for row in backup.execute("PRAGMA table_info(photos)")}
        assert "provider_asset_id" not in columns
        assert _snapshot(backup) == snapshot_before
    finally:
        backup.close()


@pytest.mark.parametrize(("schema", "version"), _OLD_SCHEMAS)
def test_default_library_exists_after_migration(tmp_path: Path, schema: str, version: int) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, schema, version)

    connection = initialize_database(path)
    try:
        assert _default_libraries(connection) == [("default", "Default", "local", "ok", None)]
    finally:
        connection.close()


def test_default_library_exists_after_fresh_create(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        assert _default_libraries(connection) == [("default", "Default", "local", "ok", None)]
    finally:
        connection.close()


@pytest.mark.parametrize("migrated", [True, False])
def test_reopening_does_not_duplicate_default_library(tmp_path: Path, migrated: bool) -> None:
    path = tmp_path / "frameflow.db"
    if migrated:
        _create(path, _V6_SCHEMA, 6)

    for _ in range(3):
        initialize_database(path).close()

    connection = sqlite3.connect(path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM libraries").fetchone() == (1,)
    finally:
        connection.close()


def test_v7_step_rolls_back_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "frameflow.db"
    _create(path, _V6_SCHEMA, 6)
    # Fail on the last statement of the step, after the tables and the column were added.
    monkeypatch.setattr(migrations, "DEFAULT_LIBRARY_SQL", "INSERT INTO no_such_table VALUES (1)")

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.OperationalError, match="no_such_table"):
            migrate(connection)
        assert get_schema_version(connection) == 6
        assert not _V7_TABLES & _tables(connection)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(photos)")}
        assert "provider_asset_id" not in columns
    finally:
        connection.close()

    monkeypatch.undo()
    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert _default_libraries(connection) == [("default", "Default", "local", "ok", None)]
    finally:
        connection.close()


def test_v8_step_adds_change_detection_columns(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v7(path)
    before = sqlite3.connect(path)
    photos_before = before.execute(
        "SELECT id, library_id, source_path, content_hash, available FROM photos ORDER BY id"
    ).fetchall()
    history_before = before.execute("SELECT * FROM photo_history ORDER BY id").fetchall()
    assert not _V8_COLUMNS & _photo_columns(before)
    before.close()

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert _photo_columns(connection) >= _V8_COLUMNS
        assert (
            connection.execute(
                "SELECT id, library_id, source_path, photo_key, available FROM photos ORDER BY id"
            ).fetchall()
            == photos_before
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM photos"
            " WHERE rendition_checksum IS NOT NULL OR change_tag IS NOT NULL"
        ).fetchone() == (0,)
        assert (
            connection.execute("SELECT * FROM photo_history ORDER BY id").fetchall()
            == history_before
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


def test_fresh_database_matches_database_migrated_from_v7(tmp_path: Path) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create_v7(migrated_path)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 11
    finally:
        migrated.close()
        fresh.close()


def test_v7_backup_is_written_before_v8_step(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v7(path)

    initialize_database(path).close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v7.bak")
    try:
        assert get_schema_version(backup) == 7
        assert not _V8_COLUMNS & _photo_columns(backup)
        assert backup.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (6,)
    finally:
        backup.close()


def test_v8_step_rolls_back_on_failure(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v7(path)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    # The first ALTER runs; the second fails because its column already exists.
    connection.execute("ALTER TABLE photos ADD COLUMN change_tag TEXT")
    connection.commit()
    try:
        with pytest.raises(sqlite3.OperationalError, match="duplicate column"):
            migrate(connection)
        assert get_schema_version(connection) == 7
        assert "rendition_checksum" not in _photo_columns(connection)
    finally:
        connection.close()


def test_v9_step_swaps_the_history_index_and_keeps_history(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v8(path)
    before = sqlite3.connect(path)
    history_before = before.execute("SELECT * FROM photo_history ORDER BY id").fetchall()
    assert _V8_HISTORY_INDEX in _history_indexes(before)
    assert _V9_INDEX not in _history_indexes(before)
    before.close()

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        indexes = _history_indexes(connection)
        assert _V9_INDEX in indexes
        assert _V8_HISTORY_INDEX not in indexes
        assert [row[2] for row in connection.execute(f"PRAGMA index_info({_V9_INDEX})")] == [
            "client_name",
            "photo_id",
            "displayed_at",
        ]
        assert (
            connection.execute("SELECT * FROM photo_history ORDER BY id").fetchall()
            == history_before
        )
    finally:
        connection.close()


def test_selection_query_is_answered_from_the_v9_index(tmp_path: Path) -> None:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        plan = " ".join(
            str(row[3])
            for row in connection.execute(
                "EXPLAIN QUERY PLAN"
                " SELECT photo_id, client_name, MAX(displayed_at) FROM photo_history"
                " WHERE client_name = ?"
                " AND photo_id IN (SELECT photo_key FROM photos WHERE library_id = ?)"
                " GROUP BY photo_id",
                ("kitchen", "default"),
            )
        )
        assert f"USING COVERING INDEX {_V9_INDEX}" in plan
    finally:
        connection.close()


def test_fresh_database_matches_database_migrated_from_v8(tmp_path: Path) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create_v8(migrated_path)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 11
    finally:
        migrated.close()
        fresh.close()


def test_v8_backup_is_written_before_v9_step(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v8(path)

    initialize_database(path).close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v8.bak")
    try:
        assert get_schema_version(backup) == 8
        assert _V8_HISTORY_INDEX in _history_indexes(backup)
        assert _V9_INDEX not in _history_indexes(backup)
        assert backup.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (6,)
    finally:
        backup.close()


class _FailingDrop:
    """A connection whose DROP INDEX fails, so a step fails after its CREATE INDEX ran."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        if sql.startswith("DROP INDEX"):
            raise sqlite3.OperationalError("drop failed")
        return self._connection.execute(sql, parameters)

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)


def test_v9_step_rolls_back_on_failure(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v8(path)

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.OperationalError, match="drop failed"):
            migrate(cast(sqlite3.Connection, _FailingDrop(connection)))
        assert get_schema_version(connection) == 8
        assert _V8_HISTORY_INDEX in _history_indexes(connection)
        assert _V9_INDEX not in _history_indexes(connection)
    finally:
        connection.close()

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert _history_indexes(connection) >= {_V9_INDEX}
        assert _V8_HISTORY_INDEX not in _history_indexes(connection)
    finally:
        connection.close()


def test_v10_step_adds_token_ciphertext_and_keeps_displays_as_not_stored(
    tmp_path: Path,
) -> None:
    path = tmp_path / "frameflow.db"
    _create_v9(path)

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert _display_columns(connection)[-1] == "token_ciphertext"
        assert connection.execute(
            "SELECT display_id, library_id, token_sha256, token_ciphertext FROM displays"
        ).fetchall() == [("smiths-kitchen", "smiths", "a" * 64, None)]
    finally:
        connection.close()


def test_fresh_database_matches_database_migrated_from_v9(tmp_path: Path) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create_v9(migrated_path)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 11
    finally:
        migrated.close()
        fresh.close()


def test_v9_backup_is_written_before_v10_step(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v9(path)

    initialize_database(path).close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v9.bak")
    try:
        assert get_schema_version(backup) == 9
        assert "token_ciphertext" not in _display_columns(backup)
        assert backup.execute("SELECT COUNT(*) FROM displays").fetchone() == (1,)
    finally:
        backup.close()


class _FailingSql:
    """A connection whose statements starting with `prefix` (and matching params) fail."""

    def __init__(self, connection: sqlite3.Connection, prefix: str, parameters: Any = None) -> None:
        self._connection = connection
        self._prefix = prefix
        self._parameters = parameters

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        if sql.startswith(self._prefix) and self._parameters in (None, parameters):
            raise sqlite3.OperationalError("step failed")
        return self._connection.execute(sql, parameters)

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)


@pytest.mark.parametrize(
    ("prefix", "parameters"),
    [
        pytest.param("ALTER TABLE displays", None, id="alter-fails"),
        pytest.param("INSERT OR REPLACE INTO schema_version", (10,), id="stamp-fails"),
    ],
)
def test_v10_step_rolls_back_on_failure(
    tmp_path: Path, prefix: str, parameters: tuple[int] | None
) -> None:
    """The column and the v10 stamp commit together or not at all."""

    path = tmp_path / "frameflow.db"
    _create_v9(path)

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.OperationalError, match="step failed"):
            migrate(cast(sqlite3.Connection, _FailingSql(connection, prefix, parameters)))
        connection.rollback()
        assert get_schema_version(connection) == 9
        assert "token_ciphertext" not in _display_columns(connection)
    finally:
        connection.close()

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        assert "token_ciphertext" in _display_columns(connection)
    finally:
        connection.close()


def _create_v10(path: Path) -> None:
    """Create a v10 database with local, ck and ss photos, each with display history.

    A v6 file (see _create: two attached local photos and one detached) migrated with only
    the steps up to v10, plus a ck and an ss library holding one reference photo each.
    """

    _create(path, _V6_SCHEMA, 6)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.delitem(migrations._STEPS, 10)
            migrate(connection)
        assert get_schema_version(connection) == 10
        for library_id, provider in (("smiths", "ck"), ("joneses", "ss")):
            connection.execute(
                "INSERT INTO libraries (id, name, provider) VALUES (?, ?, ?)",
                (library_id, library_id.title(), provider),
            )
            photo_id = f"{provider}-{'b' * 64}"
            connection.execute(
                "INSERT INTO photos (library_id, source_path, content_hash, file_size, width,"
                " height, image_format, modified_at, provider_asset_id, rendition_checksum)"
                " VALUES (?, NULL, ?, 0, 4, 3, '', '2026-01-01T00:00:00', ?, 'sum')",
                (library_id, photo_id, f"asset-{provider}"),
            )
            connection.execute(
                "INSERT INTO photo_history (photo_id, client_name) VALUES (?, ?)",
                (photo_id, f"{library_id}-kitchen"),
            )
        connection.commit()
    finally:
        connection.close()


def _v10_rows(connection: sqlite3.Connection, key_column: str) -> dict[str, list[Any]]:
    return {
        "photos": connection.execute(
            f"SELECT id, library_id, source_path, {key_column}, available, provider_asset_id"  # noqa: S608 (test column name)
            " FROM photos ORDER BY id"
        ).fetchall(),
        "history": connection.execute(
            "SELECT id, photo_id, displayed_at, client_name FROM photo_history ORDER BY id"
        ).fetchall(),
        "sequence": connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'photos'"
        ).fetchall(),
    }


def test_v11_step_keeps_every_photo_id_and_history_row(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v10(path)
    before_connection = sqlite3.connect(path)
    before = _v10_rows(before_connection, "content_hash")
    before_connection.close()

    connection = initialize_database(path)
    try:
        assert get_schema_version(connection) == 11
        columns = _photo_columns(connection)
        assert "photo_key" in columns
        assert "content_hash" not in columns
        after = _v10_rows(connection, "photo_key")
        assert after == before
        # Attached local, detached local, ck and ss rows all survive with their history.
        kinds = {(row[1], row[2] is None, row[5] is not None) for row in after["photos"]}
        assert kinds == {
            ("default", False, False),
            ("default", True, False),
            ("smiths", True, True),
            ("joneses", True, True),
        }
        assert {row[3][:3] for row in after["photos"] if row[5] is not None} == {"ck-", "ss-"}
        assert len(after["history"]) == 8
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()


def test_v11_history_foreign_key_names_photo_key(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v10(path)

    connection = initialize_database(path)
    try:
        foreign_keys = connection.execute("PRAGMA foreign_key_list(photo_history)").fetchall()
        assert [(row[2], row[3], row[4], row[6]) for row in foreign_keys] == [
            ("photos", "photo_id", "photo_key", "CASCADE")
        ]
        indexes = {str(row[1]) for row in connection.execute("PRAGMA index_list(photos)")}
        assert "idx_photos_photo_key" in indexes
        assert "idx_photos_content_hash" not in indexes

        photo_id = f"ck-{'b' * 64}"
        connection.execute("DELETE FROM photos WHERE photo_key = ?", (photo_id,))
        assert connection.execute(
            "SELECT COUNT(*) FROM photo_history WHERE photo_id = ?", (photo_id,)
        ).fetchone() == (0,)
    finally:
        connection.close()


def test_fresh_database_matches_database_migrated_from_v10(tmp_path: Path) -> None:
    migrated_path = tmp_path / "migrated.db"
    _create_v10(migrated_path)
    migrated = initialize_database(migrated_path)
    fresh = initialize_database(tmp_path / "fresh.db")
    try:
        assert _shape(migrated) == _shape(fresh)
        assert get_schema_version(migrated) == get_schema_version(fresh) == 11
    finally:
        migrated.close()
        fresh.close()


def test_v10_backup_is_written_before_v11_step(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    _create_v10(path)

    initialize_database(path).close()

    backup = sqlite3.connect(tmp_path / "frameflow.db.v10.bak")
    try:
        assert get_schema_version(backup) == 10
        assert "content_hash" in _photo_columns(backup)
        assert "photo_key" not in _photo_columns(backup)
        assert backup.execute("SELECT COUNT(*) FROM photos").fetchone() == (5,)
    finally:
        backup.close()


def _assert_still_v10_then_migrates(path: Path, connection: sqlite3.Connection) -> None:
    connection.rollback()
    assert get_schema_version(connection) == 10
    assert "content_hash" in _photo_columns(connection)
    indexes = {str(row[1]) for row in connection.execute("PRAGMA index_list(photos)")}
    assert "idx_photos_content_hash" in indexes
    assert "idx_photos_photo_key" not in indexes
    connection.close()

    migrated = initialize_database(path)
    try:
        assert get_schema_version(migrated) == 11
        assert "photo_key" in _photo_columns(migrated)
    finally:
        migrated.close()


@pytest.mark.parametrize(
    ("prefix", "parameters"),
    [
        pytest.param("ALTER TABLE photos RENAME COLUMN", None, id="rename-fails"),
        pytest.param("CREATE INDEX IF NOT EXISTS idx_photos_photo_key", None, id="index-fails"),
        pytest.param("INSERT OR REPLACE INTO schema_version", (11,), id="stamp-fails"),
    ],
)
def test_v11_step_rolls_back_on_failure(
    tmp_path: Path, prefix: str, parameters: tuple[int] | None
) -> None:
    """The rename, the index and the v11 stamp commit together or not at all."""

    path = tmp_path / "frameflow.db"
    _create_v10(path)

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    with pytest.raises(sqlite3.OperationalError, match="step failed"):
        migrate(cast(sqlite3.Connection, _FailingSql(connection, prefix, parameters)))
    _assert_still_v10_then_migrates(path, connection)


class _StubPragma:
    """A connection that answers one PRAGMA with fixed rows, as if the rename went wrong."""

    def __init__(self, connection: sqlite3.Connection, pragma: str, rows_sql: str) -> None:
        self._connection = connection
        self._pragma = pragma
        self._rows_sql = rows_sql

    def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
        if sql == self._pragma:
            return self._connection.execute(self._rows_sql)
        return self._connection.execute(sql, parameters)

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)


@pytest.mark.parametrize(
    ("pragma", "rows_sql", "message"),
    [
        pytest.param(
            "PRAGMA foreign_key_list(photo_history)",
            "SELECT 0, 0, 'photos', 'photo_id', 'content_hash', 'NO ACTION', 'CASCADE', 'NONE'",
            "did not follow the rename",
            id="foreign-key-not-renamed",
        ),
        pytest.param(
            "PRAGMA foreign_key_check",
            "SELECT 'photo_history', 1, 'photos', 0",
            "foreign_key_check failed",
            id="foreign-key-violation",
        ),
    ],
)
def test_v11_step_aborts_when_the_foreign_key_check_fails(
    tmp_path: Path, pragma: str, rows_sql: str, message: str
) -> None:
    path = tmp_path / "frameflow.db"
    _create_v10(path)

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    with pytest.raises(MigrationError, match=message):
        migrate(cast(sqlite3.Connection, _StubPragma(connection, pragma, rows_sql)))
    _assert_still_v10_then_migrates(path, connection)
