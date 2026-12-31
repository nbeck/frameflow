"""Photo service tests."""

import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.rotation import RotationEngine
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit

HeicFactory = Callable[[Path, tuple[int, int]], Path]


def test_photo_service_returns_and_records_next_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        photo_path = tmp_path / "photo.jpg"
        photo_path.write_bytes(b"fake")
        photo = Photo(
            id="hash-1",
            library_id="default",
            source=LocalSource(photo_path),
            content_hash="hash-1",
            file_size=123,
            width=100,
            height=100,
            image_format="JPEG",
            modified_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        photo_repository.upsert(photo)

        selected = service.get_next_photo("default", "kitchen-dakboard")

        assert selected == photo

        history = history_repository.recent_for_client("default", "kitchen-dakboard")

        assert len(history) == 1
        assert history[0].photo_id == "hash-1"
        assert history[0].client_id == "kitchen-dakboard"
    finally:
        database.close()


def test_photo_service_maintains_independent_history_per_client(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        for i in (1, 2):
            photo_path = tmp_path / f"photo-{i}.jpg"
            photo_path.write_bytes(b"fake")
            photo_repository.upsert(
                Photo(
                    id=f"hash-{i}",
                    library_id="default",
                    source=LocalSource(photo_path),
                    content_hash=f"hash-{i}",
                    file_size=123,
                    width=100,
                    height=100,
                    image_format="JPEG",
                    modified_at=datetime(2026, 1, i, tzinfo=UTC),
                )
            )

        service.get_next_photo("default", "client-a")
        service.get_next_photo("default", "client-b")

        history_a = history_repository.recent_for_client("default", "client-a")
        history_b = history_repository.recent_for_client("default", "client-b")

        assert len(history_a) == 1
        assert all(e.client_id == "client-a" for e in history_a)
        assert len(history_b) == 1
        assert all(e.client_id == "client-b" for e in history_b)
    finally:
        database.close()


def test_photo_service_returns_none_when_no_photos(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        service = PhotoService(
            photo_repository=PhotoRepository(database),
            history_repository=RotationHistoryRepository(database),
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        assert service.get_next_photo("default", "kitchen-dakboard") is None
    finally:
        database.close()


def test_get_next_photo_returns_none_when_source_file_missing(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        missing_path = tmp_path / "gone.jpg"
        photo = Photo(
            id="hash-gone",
            library_id="default",
            source=LocalSource(missing_path),
            content_hash="hash-gone",
            file_size=123,
            width=100,
            height=100,
            image_format="JPEG",
            modified_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        photo_repository.upsert(photo)

        result = service.get_next_photo("default", "kitchen-dakboard")

        assert result is None
        assert history_repository.recent_for_client("default", "kitchen-dakboard") == []
        assert photo_repository.list_all("default") == []
    finally:
        database.close()


def test_get_next_photo_rotates_through_all_photos(tmp_path: Path) -> None:
    # Regression: repeated calls must advance through all photos in the library,
    # not return the same photo every time.
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        for i in range(1, 4):
            photo_path = tmp_path / f"photo-{i}.jpg"
            photo_path.write_bytes(b"fake")
            photo_repository.upsert(
                Photo(
                    id=f"hash-{i}",
                    library_id="default",
                    source=LocalSource(photo_path),
                    content_hash=f"hash-{i}",
                    file_size=4,
                    width=100,
                    height=100,
                    image_format="JPEG",
                    modified_at=datetime(2026, 1, i, tzinfo=UTC),
                )
            )

        ids = [service.get_next_photo("default", "kitchen").id for _ in range(3)]  # type: ignore[union-attr]

        assert len(set(ids)) == 3, f"Expected 3 distinct photos, got: {ids}"
    finally:
        database.close()


def test_get_next_photo_cycles_a_library_larger_than_the_history_window(
    tmp_path: Path,
) -> None:
    # Regression (#163): selection read only the newest 100 history rows, so a display
    # cycled its 101 lowest IDs and never reached the rest of a larger library.
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=RotationHistoryRepository(database),
            selection_service=PhotoSelectionService(RotationEngine()),
        )
        library_size = 105
        for i in range(1, library_size + 1):
            photo_path = tmp_path / f"photo-{i:03d}.jpg"
            photo_path.write_bytes(b"fake")
            photo_repository.upsert(
                Photo(
                    id=f"hash-{i:03d}",
                    library_id="default",
                    source=LocalSource(photo_path),
                    content_hash=f"hash-{i:03d}",
                    file_size=4,
                    width=100,
                    height=100,
                    image_format="JPEG",
                    modified_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )

        served: list[str] = []
        for _ in range(library_size):
            photo = service.get_next_photo("default", "kitchen")
            assert photo is not None
            served.append(photo.id)

        repeats = [(n, i) for n, i in enumerate(served, 1) if i in served[: n - 1]]
        assert len(set(served)) == library_size, (
            f"{len(set(served))} distinct photos in {library_size} serves;"
            f" first repeat: serve {repeats[0][0]} returned {repeats[0][1]}"
        )
        # The lap is complete, so the next lap starts with the first photo served.
        lap_two = service.get_next_photo("default", "kitchen")
        assert lap_two is not None and lap_two.id == served[0]
    finally:
        database.close()


def test_get_next_photo_is_safe_under_concurrent_requests(tmp_path: Path) -> None:
    # Regression: concurrent requests must not all select the same photo (TOCTOU
    # race) and must not raise InterfaceError from simultaneous sqlite3 access.
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)

        for i in range(1, 4):
            photo_path = tmp_path / f"photo-{i}.jpg"
            photo_path.write_bytes(b"fake")
            photo_repository.upsert(
                Photo(
                    id=f"hash-{i}",
                    library_id="default",
                    source=LocalSource(photo_path),
                    content_hash=f"hash-{i}",
                    file_size=4,
                    width=100,
                    height=100,
                    image_format="JPEG",
                    modified_at=datetime(2026, 1, i, tzinfo=UTC),
                )
            )

        results: list[str | None] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(4)

        def call_service() -> None:
            service = PhotoService(
                photo_repository=PhotoRepository(database),
                history_repository=RotationHistoryRepository(database),
                selection_service=PhotoSelectionService(RotationEngine()),
            )
            try:
                barrier.wait()
                photo = service.get_next_photo("default", "kitchen")
                results.append(photo.id if photo else None)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=call_service) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Concurrent requests raised: {errors}"
        assert len(results) == 4
        # All 3 photos must appear; the 4th call wraps back to the first
        unique_photos = {r for r in results if r is not None}
        assert len(unique_photos) == 3, f"Rotation did not advance through all photos: {results}"
    finally:
        database.close()


def test_get_next_photo_skips_missing_file_and_serves_next(tmp_path: Path) -> None:
    # "hash-a" (present) sorts before "hash-z" (missing), so the present photo
    # is selected first and history is recorded. On the second call, "hash-z"
    # is LRU and selected, but its file is missing: it is marked unavailable,
    # gets no history entry, and the next eligible photo ("hash-a") is served.
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        present_path = tmp_path / "present.jpg"
        present_path.write_bytes(b"fake")
        missing_path = tmp_path / "gone.jpg"

        photo_repository.upsert(
            Photo(
                id="hash-a",
                library_id="default",
                source=LocalSource(present_path),
                content_hash="hash-a",
                file_size=4,
                width=100,
                height=100,
                image_format="JPEG",
                modified_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        photo_repository.upsert(
            Photo(
                id="hash-z",
                library_id="default",
                source=LocalSource(missing_path),
                content_hash="hash-z",
                file_size=4,
                width=100,
                height=100,
                image_format="JPEG",
                modified_at=datetime(2026, 1, 2, tzinfo=UTC),
            )
        )

        first = service.get_next_photo("default", "kitchen-dakboard")
        assert first is not None and first.id == "hash-a"

        second = service.get_next_photo("default", "kitchen-dakboard")
        assert second is not None and second.id == "hash-a"

        history = history_repository.recent_for_client("default", "kitchen-dakboard")
        assert [event.photo_id for event in history] == ["hash-a", "hash-a"]

        available = photo_repository.list_all("default")
        assert len(available) == 1
        assert available[0].id == "hash-a"
    finally:
        database.close()


def _jpeg_photo(path: Path, photo_id: str) -> Photo:
    Image.new("RGB", (64, 48), (200, 100, 50)).save(path, format="JPEG")
    return Photo(id=photo_id, library_id="default", source=LocalSource(path), content_hash=photo_id)


def _display_service(
    database: sqlite3.Connection, tmp_path: Path, failures: DisplayFailures | None = None
) -> PhotoService:
    return PhotoService(
        photo_repository=PhotoRepository(database),
        history_repository=RotationHistoryRepository(database),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=DisplayImageCache(tmp_path / "generated", 1920),
        display_failures=failures or DisplayFailures(),
    )


def test_get_next_photo_returns_none_when_every_file_is_missing(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        history_repository = RotationHistoryRepository(database)
        for name in ("hash-a", "hash-b"):
            photo_repository.upsert(
                Photo(
                    id=name,
                    library_id="default",
                    source=LocalSource(tmp_path / f"{name}.jpg"),
                    content_hash=name,
                )
            )
        service = PhotoService(
            photo_repository=photo_repository,
            history_repository=history_repository,
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        assert service.get_next_photo("default", "kitchen") is None
        assert photo_repository.list_all("default") == []
        assert history_repository.recent_for_client("default", "kitchen") == []
    finally:
        database.close()


def test_get_next_display_image_skips_missing_file(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        missing = Photo(
            id="hash-a",
            library_id="default",
            source=LocalSource(tmp_path / "gone.jpg"),
            content_hash="hash-a",
        )
        good = _jpeg_photo(tmp_path / "good.jpg", "hash-b")
        photo_repository.upsert(missing)
        photo_repository.upsert(good)
        service = _display_service(database, tmp_path)

        served = service.get_next_display_image("default", "kitchen")

        assert served is not None and served.photo.id == "hash-b"
        assert served.path.is_file() and served.path.is_relative_to(tmp_path / "generated")
        assert [p.id for p in photo_repository.list_all("default")] == ["hash-b"]
        history = RotationHistoryRepository(database).recent_for_client("default", "kitchen")
        assert [event.photo_id for event in history] == ["hash-b"]
    finally:
        database.close()


def test_get_next_display_image_skips_undecodable_photo_once(
    tmp_path: Path, make_data_truncated_heic: HeicFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_repository = PhotoRepository(database)
        bad_path = make_data_truncated_heic(tmp_path / "bad.heic", (64, 48))
        bad = Photo(
            id="hash-a", library_id="default", source=LocalSource(bad_path), content_hash="hash-a"
        )
        good = _jpeg_photo(tmp_path / "good.jpg", "hash-b")
        photo_repository.upsert(bad)
        photo_repository.upsert(good)
        failures = DisplayFailures()
        service = _display_service(database, tmp_path, failures)

        attempts: list[str] = []
        original = DisplayImageCache.get_or_create

        def spy(self: DisplayImageCache, photo: Photo) -> Path:
            attempts.append(photo.id)
            return original(self, photo)

        monkeypatch.setattr(DisplayImageCache, "get_or_create", spy)

        first = service.get_next_display_image("default", "kitchen")
        second = service.get_next_display_image("default", "kitchen")

        assert first is not None and first.photo.id == "hash-b"
        assert second is not None and second.photo.id == "hash-b"
        assert attempts == ["hash-a", "hash-b", "hash-b"]
        assert [(f.photo_id, f.error) for f in failures.snapshot()] == [("hash-a", "ValueError")]
        history = RotationHistoryRepository(database).recent_for_client("default", "kitchen")
        assert {event.photo_id for event in history} == {"hash-b"}
        # A decode failure is not a missing file: the photo stays available.
        assert {p.id for p in photo_repository.list_all("default")} == {"hash-a", "hash-b"}
    finally:
        database.close()


def test_get_next_display_image_returns_none_when_only_photo_is_undecodable(
    tmp_path: Path, make_data_truncated_heic: HeicFactory
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        bad_path = make_data_truncated_heic(tmp_path / "bad.heic", (64, 48))
        PhotoRepository(database).upsert(
            Photo(
                id="hash-a",
                library_id="default",
                source=LocalSource(bad_path),
                content_hash="hash-a",
            )
        )
        failures = DisplayFailures()
        service = _display_service(database, tmp_path, failures)

        assert service.get_next_display_image("default", "kitchen") is None
        assert failures.contains("hash-a")
        assert RotationHistoryRepository(database).recent_for_client("default", "kitchen") == []
    finally:
        database.close()


def test_get_next_display_image_write_failure_propagates_without_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        PhotoRepository(database).upsert(_jpeg_photo(tmp_path / "good.jpg", "hash-a"))
        failures = DisplayFailures()
        service = _display_service(database, tmp_path, failures)

        def fail_replace(src: str, dst: Path) -> None:
            raise OSError("No space left on device")

        monkeypatch.setattr("frameflow.derivatives.display.os.replace", fail_replace)

        with pytest.raises(OSError):
            service.get_next_display_image("default", "kitchen")

        assert not failures.contains("hash-a")
        assert RotationHistoryRepository(database).recent_for_client("default", "kitchen") == []
    finally:
        database.close()


def test_get_next_display_image_requires_a_cache(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        service = PhotoService(
            photo_repository=PhotoRepository(database),
            history_repository=RotationHistoryRepository(database),
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        with pytest.raises(RuntimeError, match="display image cache"):
            service.get_next_display_image("default", "kitchen")
    finally:
        database.close()


def test_local_display_hit_is_not_touched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        PhotoRepository(database).upsert(_jpeg_photo(tmp_path / "good.jpg", "hash-b"))
        service = _display_service(database, tmp_path)
        touched: list[Path] = []
        monkeypatch.setattr(DisplayImageCache, "touch", lambda self, path: touched.append(path))

        assert service.get_next_display_image("default", "kitchen") is not None
        assert service.get_next_display_image("default", "kitchen") is not None  # a cache hit
        assert touched == []
    finally:
        database.close()


def test_a_failed_request_releases_the_connection_and_the_next_one_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#197: one failed history write must not stop every later request."""

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        photo_path = tmp_path / "photo.jpg"
        photo_path.write_bytes(b"fake")
        photos = PhotoRepository(database)
        photos.upsert(
            Photo(
                id="hash-1",
                library_id="default",
                source=LocalSource(photo_path),
                content_hash="hash-1",
                file_size=4,
                width=1,
                height=1,
                image_format="JPEG",
            )
        )
        service = PhotoService(
            photo_repository=photos,
            history_repository=RotationHistoryRepository(database),
            selection_service=PhotoSelectionService(RotationEngine()),
        )

        def leaves_a_transaction_open(*_args: object) -> None:
            database.execute("BEGIN IMMEDIATE")
            raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as patch:
            patch.setattr(RotationHistoryRepository, "record", leaves_a_transaction_open)
            with pytest.raises(sqlite3.OperationalError):
                service.get_next_photo("default", "kitchen")

        assert not database.in_transaction
        served = service.get_next_photo("default", "kitchen")
        assert served is not None and served.id == "hash-1"
    finally:
        database.close()
