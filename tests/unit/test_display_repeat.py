"""Display repeat window: a display that asks again within it gets the same photo (#177)."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image

from frameflow.derivatives import DisplayImageCache
from frameflow.domain import LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.rotation import RotationEngine
from frameflow.services import PhotoService
from frameflow.services.display_repeat import DisplayRepeatWindow
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self) -> None:
        self.t = 500.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        yield connection
    finally:
        connection.close()


def _add_photos(database: sqlite3.Connection, tmp_path: Path, *names: str) -> None:
    repository = PhotoRepository(database)
    for index, name in enumerate(names):
        path = tmp_path / f"{name}.jpg"
        Image.new("RGB", (64, 48), (index * 40, 100, 50)).save(path, format="JPEG")
        repository.upsert(
            Photo(id=name, library_id="default", source=LocalSource(path), content_hash=name)
        )


def _service(
    database: sqlite3.Connection, tmp_path: Path, window: DisplayRepeatWindow | None
) -> PhotoService:
    return PhotoService(
        photo_repository=PhotoRepository(database),
        history_repository=RotationHistoryRepository(database),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=DisplayImageCache(tmp_path / "generated", 1920),
        repeat_window=window,
    )


def _history(database: sqlite3.Connection, client_id: str) -> list[str]:
    events = RotationHistoryRepository(database).recent_for_client("default", client_id)
    return [event.photo_id for event in events]


def _photo_id(service: PhotoService, client_id: str = "kitchen") -> str:
    served = service.get_next_display_image("default", client_id)
    assert served is not None
    return served.photo.id


def test_second_request_inside_the_window_gets_the_same_photo_and_no_history(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(10, Clock()))

    first = service.get_next_display_image("default", "kitchen")
    second = service.get_next_display_image("default", "kitchen")

    assert first is not None and second is not None
    assert second.photo.id == first.photo.id
    assert second.path == first.path
    assert _history(database, "kitchen") == [first.photo.id]


def test_after_the_window_the_next_photo_is_served(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    clock = Clock()
    service = _service(database, tmp_path, DisplayRepeatWindow(10, clock))

    first = _photo_id(service)
    clock.t += 9.9
    assert _photo_id(service) == first
    clock.t += 0.1
    second = _photo_id(service)

    assert second != first
    assert len(_history(database, "kitchen")) == 2


def test_zero_seconds_turns_the_window_off(database: sqlite3.Connection, tmp_path: Path) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(0, Clock()))

    served = [_photo_id(service), _photo_id(service)]

    assert served[0] != served[1]
    assert len(_history(database, "kitchen")) == 2


def test_a_photo_made_unavailable_inside_the_window_is_not_repeated(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(10, Clock()))
    first = _photo_id(service)
    database.execute("UPDATE photos SET available = 0 WHERE content_hash = ?", (first,))
    database.commit()

    second = _photo_id(service)

    assert second != first
    assert _history(database, "kitchen") == [second, first]


def test_a_deleted_jpeg_inside_the_window_is_not_repeated(
    database: sqlite3.Connection, tmp_path: Path
) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(10, Clock()))
    first = service.get_next_display_image("default", "kitchen")
    assert first is not None
    first.path.unlink()

    second = _photo_id(service)

    assert second != first.photo.id
    assert len(_history(database, "kitchen")) == 2


def test_displays_do_not_share_a_window(database: sqlite3.Connection, tmp_path: Path) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(10, Clock()))

    kitchen = _photo_id(service, "kitchen")
    hall = _photo_id(service, "hall")

    assert kitchen == hall  # both start from the same empty history
    assert _history(database, "kitchen") == [kitchen]
    assert _history(database, "hall") == [hall]
    assert _photo_id(service, "hall") == hall


def test_get_next_photo_ignores_the_window(database: sqlite3.Connection, tmp_path: Path) -> None:
    _add_photos(database, tmp_path, "hash-a", "hash-b")
    service = _service(database, tmp_path, DisplayRepeatWindow(10, Clock()))
    _photo_id(service)

    originals = [service.get_next_photo("default", "kitchen") for _ in range(2)]

    assert all(photo is not None for photo in originals)
    assert len(_history(database, "kitchen")) == 3


def test_window_forgets_nothing_it_was_not_told(tmp_path: Path) -> None:
    clock = Clock()
    window = DisplayRepeatWindow(10, clock)

    assert window.recent("default", "kitchen") is None
    window.remember("default", "kitchen", "hash-a", tmp_path / "a.jpg")
    recent = window.recent("default", "kitchen")

    assert recent is not None
    assert (recent.photo_id, recent.path, recent.age_seconds) == ("hash-a", tmp_path / "a.jpg", 0)
    assert window.recent("other", "kitchen") is None
