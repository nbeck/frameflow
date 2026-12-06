import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from frameflow.domain import DisplayEvent, LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.storage import PhotoConflictError, PhotoRepository, initialize_database

pytestmark = pytest.mark.unit


def test_photo_repository_insert(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)

        repository.upsert(
            Photo(
                id="abc123",
                library_id="family",
                source=LocalSource(Path("/photos/family.jpg")),
                content_hash="abc123",
                file_size=12345,
                width=640,
                height=480,
                image_format="JPEG",
                modified_at=modified_at,
            )
        )

        assert repository.count() == 1
    finally:
        database.close()


def test_photo_repository_get_by_id_returns_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)
        photo = Photo(
            id="abc123",
            library_id="family",
            source=LocalSource(Path("/photos/family.jpg")),
            content_hash="abc123",
            file_size=12345,
            width=640,
            height=480,
            image_format="JPEG",
            modified_at=modified_at,
        )
        repository.upsert(photo)

        # Photo.id == content_hash in the current filesystem implementation
        result = repository.get_by_id("family", "abc123")

        assert result is not None
        assert result.id == "abc123"
        assert result.source_path == Path("/photos/family.jpg")
    finally:
        database.close()


def test_photo_repository_get_by_id_returns_none_for_unknown_id(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)

        assert repository.get_by_id("family", "does-not-exist") is None
    finally:
        database.close()


def test_photo_repository_upsert(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)

        photo = Photo(
            id="abc123",
            library_id="family",
            source=LocalSource(Path("/photos/family.jpg")),
            content_hash="abc123",
            file_size=12345,
            width=640,
            height=480,
            image_format="JPEG",
            modified_at=modified_at,
        )

        repository.upsert(photo)
        repository.upsert(photo)

        assert repository.count() == 1
    finally:
        database.close()


def _make_photo(n: int) -> Photo:
    return Photo(
        id=f"hash-{n}",
        library_id="family",
        source=LocalSource(Path(f"/photos/photo-{n}.jpg")),
        content_hash=f"hash-{n}",
        file_size=100,
        width=100,
        height=100,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_list_all_excludes_unavailable_photos(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        repository.upsert(_make_photo(1))
        repository.upsert(_make_photo(2))

        repository.mark_unavailable("family", {Path("/photos/photo-1.jpg")})

        photos = repository.list_all("family")

        assert len(photos) == 1
        assert photos[0].id == "hash-2"
    finally:
        database.close()


def test_upsert_restores_available_flag(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        photo = _make_photo(1)
        repository.upsert(photo)
        assert photo.source_path is not None
        repository.mark_unavailable("family", {photo.source_path})

        assert repository.list_all("family") == []

        repository.upsert(photo)

        assert len(repository.list_all("family")) == 1
    finally:
        database.close()


def test_mark_unavailable_returns_actual_rows_updated(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        repository.upsert(_make_photo(1))
        repository.upsert(_make_photo(2))

        count = repository.mark_unavailable(
            "family",
            {
                Path("/photos/photo-1.jpg"),
                Path("/photos/photo-2.jpg"),
                Path("/photos/does-not-exist.jpg"),
            },
        )

        assert count == 2
    finally:
        database.close()


def test_mark_unavailable_empty_set_returns_zero(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)

        assert repository.mark_unavailable("family", set()) == 0
    finally:
        database.close()


def _photo(content_hash: str, path: str) -> Photo:
    return Photo(
        id=content_hash,
        library_id="family",
        source=LocalSource(Path(path)),
        content_hash=content_hash,
        file_size=100,
        width=640,
        height=480,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_upsert_moves_existing_photo_to_new_path_with_same_hash(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("abc123", "/photos/old.jpg"))
        repository.mark_unavailable("family", {Path("/photos/old.jpg")})
        (row_id,) = database.execute("SELECT id FROM photos").fetchone()

        repository.upsert(_photo("abc123", "/photos/2026/new.jpg"))

        assert repository.count() == 1
        assert database.execute("SELECT id FROM photos").fetchone() == (row_id,)
        assert repository.list_paths("family") == {Path("/photos/2026/new.jpg")}
        moved = repository.get_by_id("family", "abc123")
        assert moved is not None
        assert moved.source_path == Path("/photos/2026/new.jpg")
        assert [p.id for p in repository.list_all("family")] == ["abc123"]
    finally:
        database.close()


def test_upsert_conflict_raises_photo_conflict_error_and_keeps_connection_usable(
    tmp_path: Path,
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("hash-a", "/photos/a.jpg"))
        # A path is always freed before the write (ADR-0012), so force a constraint failure.
        database.execute("""
            CREATE TRIGGER reject_b BEFORE INSERT ON photos
            WHEN NEW.source_path = '/photos/b.jpg'
            BEGIN SELECT RAISE(ABORT, 'rejected'); END
            """)

        with pytest.raises(PhotoConflictError) as excinfo:
            repository.upsert(_photo("hash-b", "/photos/b.jpg"))

        assert excinfo.value.source_path == Path("/photos/b.jpg")
        assert isinstance(excinfo.value.__cause__, sqlite3.IntegrityError)
        assert repository.list_paths("family") == {Path("/photos/a.jpg")}

        repository.upsert(_photo("hash-c", "/photos/c.jpg"))
        assert repository.count() == 2
    finally:
        database.close()


def _display(database: sqlite3.Connection, photo_id: str) -> None:
    RotationHistoryRepository(database).record(
        "family",
        DisplayEvent(photo_id=photo_id, client_id="kitchen", displayed_at=datetime.now(UTC)),
    )


def _rows(database: sqlite3.Connection) -> list[tuple[str | None, str, int]]:
    return database.execute(
        "SELECT source_path, content_hash, available FROM photos ORDER BY content_hash"
    ).fetchall()


def test_new_content_at_displayed_path_detaches_old_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        _display(database, "old")

        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert _rows(database) == [("/photos/a.jpg", "new", 1), (None, "old", 0)]
        assert [p.id for p in repository.list_all("family")] == ["new"]
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()


def test_new_content_at_undisplayed_path_deletes_old_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        repository.mark_unavailable("family", {Path("/photos/a.jpg")})

        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert _rows(database) == [("/photos/a.jpg", "new", 1)]
    finally:
        database.close()


def test_detached_photo_is_reattached_when_its_content_returns(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        (row_id,) = database.execute("SELECT id FROM photos").fetchone()
        _display(database, "old")
        repository.upsert(_photo("new", "/photos/a.jpg"))

        repository.upsert(_photo("old", "/photos/a.jpg"))  # the edit is reverted

        # "new" was never displayed, so it is deleted; "old" is back on its own row.
        assert _rows(database) == [("/photos/a.jpg", "old", 1)]
        assert database.execute("SELECT id FROM photos WHERE content_hash = 'old'").fetchone() == (
            row_id,
        )
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()


def test_detached_photos_are_hidden_from_path_and_id_lookups(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        _display(database, "old")
        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert repository.list_paths("family") == {Path("/photos/a.jpg")}
        assert repository.get_by_id("family", "old") is None
        assert repository.get_by_id("family", "new") is not None

        assert repository.delete_missing(set()) == 1
        assert _rows(database) == [(None, "old", 0)]
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()
