"""Display, history, cache and sync isolation between libraries (RM2a, #140)."""

import hashlib
import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate
from frameflow.rotation import RotationEngine
from frameflow.services import PhotoService, PhotoSynchronizer
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.integration


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        yield connection
    finally:
        connection.close()


def _jpeg_photo(path: Path, photo_id: str, library_id: str) -> Photo:
    Image.new("RGB", (64, 48), (200, 100, 50)).save(path, format="JPEG")
    return Photo(
        id=photo_id, library_id=library_id, source=LocalSource(path), content_hash=photo_id
    )


def _insert_reference(database: sqlite3.Connection, library_id: str, asset_id: str) -> str:
    digest = hashlib.sha256(f"ck\n{library_id}\n{asset_id}".encode()).hexdigest()
    photo_id = f"ck-{digest}"
    database.execute(
        "INSERT INTO photos (library_id, source_path, file_size, width, height, image_format,"
        " modified_at, content_hash, available, provider_asset_id)"
        " VALUES (?, NULL, 0, 0, 0, '', '', ?, 1, ?)",
        (library_id, photo_id, asset_id),
    )
    database.commit()
    return photo_id


def _service(
    database: sqlite3.Connection,
    cache: DisplayImageCache | None = None,
    failures: DisplayFailures | None = None,
) -> PhotoService:
    return PhotoService(
        photo_repository=PhotoRepository(database),
        history_repository=RotationHistoryRepository(database),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=cache,
        display_failures=failures,
    )


def _history(database: sqlite3.Connection) -> list[str]:
    return [row[0] for row in database.execute("SELECT photo_id FROM photo_history")]


def _available(database: sqlite3.Connection) -> list[tuple[str, int]]:
    return database.execute(
        "SELECT content_hash, available FROM photos ORDER BY content_hash"
    ).fetchall()


def test_display_in_one_library_never_sees_another(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_jpeg_photo(tmp_path / "a.jpg", "a" * 64, "family"))
    repository.upsert(_jpeg_photo(tmp_path / "b.jpg", "b" * 64, "work"))
    cache = DisplayImageCache(tmp_path / "generated", 1920)
    service = _service(database, cache)

    served = [service.get_next_display_image("family", "kitchen") for _ in range(3)]

    assert [image.photo.id for image in served if image] == ["a" * 64] * 3
    assert _history(database) == ["a" * 64] * 3
    generated = {path.stem for path in (tmp_path / "generated").rglob("*.jpg")}
    assert generated == {"a" * 64}


def test_photo_deleted_before_recording_is_still_served_without_history(
    database: sqlite3.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photo = _jpeg_photo(tmp_path / "a.jpg", "a" * 64, "family")
    PhotoRepository(database).upsert(photo)
    cache = DisplayImageCache(tmp_path / "generated", 1920)
    prepare = cache.get_or_create

    def prepare_then_sync_deletes(selected: Photo) -> Path:
        path = prepare(selected)
        # A sync removes the photo between selection and recording.
        database.execute("DELETE FROM photos WHERE content_hash = ?", (selected.id,))
        database.commit()
        return path

    monkeypatch.setattr(cache, "get_or_create", prepare_then_sync_deletes)
    service = _service(database, cache)
    caplog.set_level(logging.WARNING)

    image = service.get_next_display_image("family", "kitchen")

    assert image is not None
    assert image.photo.id == "a" * 64
    assert image.path.is_file()
    assert _history(database) == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "Photo left the library before its display was recorded; history not written:"
        f" photo_id={'a' * 64}"
    ]
    assert str(tmp_path) not in warnings[0]


def test_get_next_photo_skips_reference_photos_without_marking_them(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    reference_id = _insert_reference(database, "family", "asset-1")
    PhotoRepository(database).upsert(_jpeg_photo(tmp_path / "a.jpg", "a" * 64, "family"))
    service = _service(database)

    first = service.get_next_photo("family", "kitchen")
    second = service.get_next_photo("family", "kitchen")

    assert first is not None and second is not None
    assert first.id == second.id == "a" * 64
    assert _available(database) == [("a" * 64, 1), (reference_id, 1)]


def test_get_next_photo_returns_none_for_a_reference_only_library(
    database: sqlite3.Connection,
) -> None:
    reference_id = _insert_reference(database, "family", "asset-1")

    assert _service(database).get_next_photo("family", "kitchen") is None
    assert _available(database) == [(reference_id, 1)]
    assert _history(database) == []


def test_reference_photo_display_cache_miss_is_a_display_failure(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    reference_id = _insert_reference(database, "family", "asset-1")
    failures = DisplayFailures()
    service = _service(database, DisplayImageCache(tmp_path / "generated", 1920), failures)

    assert service.get_next_display_image("family", "kitchen") is None
    assert failures.contains(reference_id)
    assert [failure.source_path for failure in failures.snapshot()] == [None]
    assert _available(database) == [(reference_id, 1)]


def test_sync_in_one_library_leaves_other_libraries_alone(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    repository = PhotoRepository(database)
    # The work library's file is gone, but only a work sync may mark it unavailable.
    repository.upsert(_jpeg_photo(tmp_path / "gone.jpg", "b" * 64, "work"))
    (tmp_path / "gone.jpg").unlink()
    family_path = tmp_path / "a.jpg"
    Image.new("RGB", (64, 48), (1, 2, 3)).save(family_path, format="JPEG")
    candidate = FileCandidate(
        library_id="family",
        path=family_path,
        filename=family_path.name,
        size=family_path.stat().st_size,
        modified_at=datetime.fromtimestamp(family_path.stat().st_mtime, UTC),
    )

    PhotoSynchronizer(repository, MetadataExtractor(), library_id="family").sync([candidate])

    assert [photo.id for photo in repository.list_all("work")] == ["b" * 64]
    assert len(repository.list_all("family")) == 1
