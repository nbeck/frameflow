import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from frameflow.domain import DisplayEvent, LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit


def _create_photo(
    database: sqlite3.Connection,
    photo_number: int,
    source_path: str,
) -> None:
    repository = PhotoRepository(database)
    repository.upsert(
        Photo(
            id=f"hash-{photo_number}",
            library_id="default",
            source=LocalSource(Path(source_path)),
            content_hash=f"hash-{photo_number}",
            file_size=100,
            width=1920,
            height=1080,
            image_format="JPEG",
            modified_at=datetime(2026, 1, photo_number, tzinfo=UTC),
        )
    )


def test_rotation_history_repository_records_event(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        _create_photo(database, 1, "/photos/photo-1.jpg")
        repository = RotationHistoryRepository(database)

        repository.record(
            "default",
            DisplayEvent(
                photo_id="hash-1",
                client_id="kitchen-dakboard",
                displayed_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        )

        assert repository.count() == 1
    finally:
        database.close()


def test_rotation_history_repository_returns_recent_events_for_client(
    tmp_path: Path,
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        _create_photo(database, 1, "/photos/photo-1.jpg")
        _create_photo(database, 2, "/photos/photo-2.jpg")
        _create_photo(database, 3, "/photos/photo-3.jpg")
        repository = RotationHistoryRepository(database)

        older_event = DisplayEvent(
            photo_id="hash-1",
            client_id="kitchen-dakboard",
            displayed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        newer_event = DisplayEvent(
            photo_id="hash-2",
            client_id="kitchen-dakboard",
            displayed_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        other_client_event = DisplayEvent(
            photo_id="hash-3",
            client_id="office-dakboard",
            displayed_at=datetime(2026, 1, 3, tzinfo=UTC),
        )

        repository.record("default", older_event)
        repository.record("default", newer_event)
        repository.record("default", other_client_event)

        events = repository.recent_for_client("default", "kitchen-dakboard")

        assert events == [newer_event, older_event]
    finally:
        database.close()


def test_rotation_history_repository_respects_limit(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        _create_photo(database, 1, "/photos/photo-1.jpg")
        _create_photo(database, 2, "/photos/photo-2.jpg")
        repository = RotationHistoryRepository(database)

        repository.record(
            "default",
            DisplayEvent(
                photo_id="hash-1",
                client_id="kitchen-dakboard",
                displayed_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        )
        repository.record(
            "default",
            DisplayEvent(
                photo_id="hash-2",
                client_id="kitchen-dakboard",
                displayed_at=datetime(2026, 1, 2, tzinfo=UTC),
            ),
        )

        events = repository.recent_for_client("default", "kitchen-dakboard", limit=1)

        assert len(events) == 1
        assert events[0].photo_id == "hash-2"
    finally:
        database.close()


def test_last_displayed_for_client_returns_each_photos_latest_display(
    tmp_path: Path,
) -> None:
    # More rows than the old 100-row window: 3 photos shown 60 times each.
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        for n in (1, 2, 3):
            _create_photo(database, n, f"/photos/photo-{n}.jpg")
        repository = RotationHistoryRepository(database)
        start = datetime(2026, 1, 1, tzinfo=UTC)
        for lap in range(60):
            for n in (1, 2, 3):
                repository.record(
                    "default",
                    DisplayEvent(
                        photo_id=f"hash-{n}",
                        client_id="kitchen-dakboard",
                        displayed_at=start + timedelta(minutes=lap * 3 + n),
                    ),
                )
        # Another client's later display of photo 1 does not count for this client.
        repository.record(
            "default",
            DisplayEvent(
                photo_id="hash-1",
                client_id="office-dakboard",
                displayed_at=start + timedelta(days=1),
            ),
        )

        events = repository.last_displayed_for_client("default", "kitchen-dakboard")

        assert repository.count() == 181
        assert events == [
            DisplayEvent("hash-3", "kitchen-dakboard", start + timedelta(minutes=180)),
            DisplayEvent("hash-2", "kitchen-dakboard", start + timedelta(minutes=179)),
            DisplayEvent("hash-1", "kitchen-dakboard", start + timedelta(minutes=178)),
        ]
    finally:
        database.close()


def test_last_displayed_for_client_is_empty_for_a_client_with_no_history(
    tmp_path: Path,
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        _create_photo(database, 1, "/photos/photo-1.jpg")
        repository = RotationHistoryRepository(database)

        assert repository.last_displayed_for_client("default", "kitchen-dakboard") == []
    finally:
        database.close()


def _served(
    repository: RotationHistoryRepository, client_id: str, photo_id: str, when: datetime
) -> None:
    repository.record("default", DisplayEvent(photo_id, client_id, when))


def test_last_seen_by_client_returns_each_clients_latest_time(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = RotationHistoryRepository(database)
        assert repository.last_seen_by_client() == {}

        _create_photo(database, 1, "/photos/photo-1.jpg")
        _create_photo(database, 2, "/photos/photo-2.jpg")
        _served(repository, "kitchen", "hash-1", datetime(2026, 1, 1, tzinfo=UTC))
        _served(repository, "kitchen", "hash-2", datetime(2026, 1, 3, tzinfo=UTC))
        _served(repository, "hallway", "hash-1", datetime(2026, 1, 2, tzinfo=UTC))

        assert repository.last_seen_by_client() == {
            "kitchen": datetime(2026, 1, 3, tzinfo=UTC),
            "hallway": datetime(2026, 1, 2, tzinfo=UTC),
        }
    finally:
        database.close()


def test_count_since_counts_one_clients_events_from_a_time(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        _create_photo(database, 1, "/photos/photo-1.jpg")
        repository = RotationHistoryRepository(database)
        start = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
        for hours in (-1, 0, 0.5, 5):
            _served(repository, "kitchen", "hash-1", start + timedelta(hours=hours))
        _served(repository, "hallway", "hash-1", start + timedelta(hours=1))

        assert repository.count_since("kitchen", start) == 3
        # A since in another zone is compared in UTC.
        chicago = timezone(timedelta(hours=-6))
        assert repository.count_since("kitchen", start.astimezone(chicago)) == 3
        assert repository.count_since("kitchen", start + timedelta(hours=6)) == 0
        assert repository.count_since("nobody", start) == 0
    finally:
        database.close()
