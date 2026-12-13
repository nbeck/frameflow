"""Library-scoped reads, the read rule and reference photos (RM2a, #140)."""

import hashlib
import io
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frameflow.api.app import app
from frameflow.api.dependencies import get_photo_service
from frameflow.domain import (
    DisplayEvent,
    LocalSource,
    Photo,
    ReferenceSource,
    split_photo_id,
)
from frameflow.history import PhotoNotInLibraryError, RotationHistoryRepository
from frameflow.services import DisplayImage
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit


def _reference_id(library_id: str, asset_id: str) -> str:
    digest = hashlib.sha256(f"ck\n{library_id}\n{asset_id}".encode()).hexdigest()
    return f"ck-{digest}"


def _insert_reference(
    database: sqlite3.Connection, library_id: str, asset_id: str, *, available: int = 1
) -> str:
    photo_id = _reference_id(library_id, asset_id)
    database.execute(
        "INSERT INTO photos (library_id, source_path, file_size, width, height, image_format,"
        " modified_at, content_hash, available, provider_asset_id)"
        " VALUES (?, NULL, 0, 0, 0, '', '', ?, ?, ?)",
        (library_id, photo_id, available, asset_id),
    )
    database.commit()
    return photo_id


def _local(photo_id: str, path: str, library_id: str) -> Photo:
    return Photo(
        id=photo_id,
        library_id=library_id,
        source=LocalSource(Path(path)),
        content_hash=photo_id,
        file_size=100,
        width=640,
        height=480,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _event(photo_id: str, client_id: str = "kitchen") -> DisplayEvent:
    return DisplayEvent(photo_id=photo_id, client_id=client_id, displayed_at=datetime.now(UTC))


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        yield connection
    finally:
        connection.close()


# --- Domain ---


def test_reference_photo_has_no_source_path() -> None:
    photo = Photo(id="ck-abc", library_id="family", source=ReferenceSource("ck", "asset-1"))

    assert photo.source_path is None


def test_local_photo_source_path_is_its_file() -> None:
    assert _local("a" * 64, "/photos/a.jpg", "family").source_path == Path("/photos/a.jpg")


def test_reference_source_repr_omits_provider_asset_id() -> None:
    source = ReferenceSource("ck", "secret-asset-guid")

    assert "secret-asset-guid" not in repr(source)
    assert "secret-asset-guid" not in repr(Photo(id="ck-abc", library_id="f", source=source))


def test_split_photo_id() -> None:
    assert split_photo_id("ck-" + "b" * 64) == ("ck", "b" * 64)
    assert split_photo_id("a" * 64) == (None, "a" * 64)


# --- Repository ---


def test_list_all_and_get_by_id_are_library_scoped(database: sqlite3.Connection) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    repository.upsert(_local("b" * 64, "/photos/b.jpg", "work"))

    assert [photo.id for photo in repository.list_all("family")] == ["a" * 64]
    assert [photo.id for photo in repository.list_all("work")] == ["b" * 64]
    assert repository.get_by_id("family", "b" * 64) is None
    assert repository.get_by_id("work", "b" * 64) is not None


def test_same_provider_asset_in_two_libraries_stays_separate(
    database: sqlite3.Connection,
) -> None:
    family_id = _insert_reference(database, "family", "asset-1")
    work_id = _insert_reference(database, "work", "asset-1")
    repository = PhotoRepository(database)

    assert family_id != work_id
    assert [photo.id for photo in repository.list_all("family")] == [family_id]
    assert [photo.id for photo in repository.list_all("work")] == [work_id]
    assert repository.get_by_id("family", work_id) is None


def test_read_rule_returns_reference_rows_as_reference_sources(
    database: sqlite3.Connection,
) -> None:
    photo_id = _insert_reference(database, "family", "asset-1")

    photo = PhotoRepository(database).get_by_id("family", photo_id)

    assert photo is not None
    assert photo.source == ReferenceSource("ck", "asset-1")
    assert photo.source_path is None


def test_read_rule_hides_unavailable_reference_rows(database: sqlite3.Connection) -> None:
    photo_id = _insert_reference(database, "family", "asset-1", available=0)
    repository = PhotoRepository(database)

    assert repository.list_all("family") == []
    assert repository.get_by_id("family", photo_id) is None


def test_read_rule_hides_detached_local_rows(database: sqlite3.Connection) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    database.execute("UPDATE photos SET source_path = NULL, available = 1")
    database.commit()

    assert repository.list_all("family") == []
    assert repository.get_by_id("family", "a" * 64) is None


def test_get_by_id_hides_unavailable_local_rows(database: sqlite3.Connection) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    repository.mark_unavailable("family", {Path("/photos/a.jpg")})

    assert repository.get_by_id("family", "a" * 64) is None


def test_mixed_library_returns_local_and_reference_photos(database: sqlite3.Connection) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    reference_id = _insert_reference(database, "family", "asset-1")

    sources = {photo.id: type(photo.source) for photo in repository.list_all("family")}

    assert sources == {"a" * 64: LocalSource, reference_id: ReferenceSource}


def test_list_paths_and_mark_unavailable_are_library_scoped(
    database: sqlite3.Connection,
) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    repository.upsert(_local("b" * 64, "/photos/b.jpg", "work"))

    assert repository.list_paths("family") == {Path("/photos/a.jpg")}
    assert repository.mark_unavailable("family", {Path("/photos/b.jpg")}) == 0
    assert [photo.id for photo in repository.list_all("work")] == ["b" * 64]


def test_upsert_rejects_reference_photos(database: sqlite3.Connection) -> None:
    photo = Photo(id="ck-abc", library_id="family", source=ReferenceSource("ck", "asset-1"))

    with pytest.raises(ValueError, match="local photos only"):
        PhotoRepository(database).upsert(photo)


# --- History ---


def test_history_reads_are_library_scoped(database: sqlite3.Connection) -> None:
    repository = PhotoRepository(database)
    repository.upsert(_local("a" * 64, "/photos/a.jpg", "family"))
    repository.upsert(_local("b" * 64, "/photos/b.jpg", "work"))
    history = RotationHistoryRepository(database)
    history.record("family", _event("a" * 64))
    history.record("work", _event("b" * 64))

    assert [event.photo_id for event in history.recent_for_client("family", "kitchen")] == [
        "a" * 64
    ]
    assert [event.photo_id for event in history.recent_for_client("work", "kitchen")] == ["b" * 64]
    assert [e.photo_id for e in history.last_displayed_for_client("family", "kitchen")] == [
        "a" * 64
    ]
    assert [e.photo_id for e in history.last_displayed_for_client("work", "kitchen")] == ["b" * 64]


def test_record_rejects_a_photo_from_another_library(database: sqlite3.Connection) -> None:
    PhotoRepository(database).upsert(_local("b" * 64, "/photos/b.jpg", "work"))
    history = RotationHistoryRepository(database)

    with pytest.raises(PhotoNotInLibraryError) as excinfo:
        history.record("family", _event("b" * 64))

    assert isinstance(excinfo.value, ValueError)
    assert database.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (0,)


# --- Endpoints ---


def _jpeg(path: Path) -> Path:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color=(10, 20, 30)).save(buffer, format="JPEG")
    path.write_bytes(buffer.getvalue())
    return path


_REFERENCE = Photo(id="ck-" + "c" * 64, library_id="default", source=ReferenceSource("ck", "x"))


class _ReferenceService:
    """Serves one reference photo; the display image is a stand-in JPEG."""

    def __init__(self, display_path: Path | None = None) -> None:
        self._display_path = display_path

    def list_photos(self, library_id: str) -> list[Photo]:
        return [_REFERENCE]

    def get_photo_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        return _REFERENCE

    def get_next_photo(self, library_id: str, client_id: str) -> Photo | None:
        return _REFERENCE

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage | None:
        assert self._display_path is not None
        return DisplayImage(photo=_REFERENCE, path=self._display_path)


@pytest.mark.parametrize(
    "path", ["/photos/next?client_id=kitchen", f"/photos/{_REFERENCE.id}/thumbnail"]
)
def test_reference_photo_has_no_original_to_serve(path: str) -> None:
    app.dependency_overrides[get_photo_service] = lambda: _ReferenceService()
    try:
        response = TestClient(app).get(path)

        assert response.status_code == 404
        assert response.json() == {"detail": "Photo file not found."}
    finally:
        app.dependency_overrides.clear()


def test_display_filename_falls_back_to_photo_id(tmp_path: Path) -> None:
    display_path = _jpeg(tmp_path / "cached.jpg")
    app.dependency_overrides[get_photo_service] = lambda: _ReferenceService(display_path)
    try:
        response = TestClient(app).get("/displays/kitchen/photo")

        assert response.status_code == 200
        assert response.headers["content-disposition"] == (
            f'inline; filename="{_REFERENCE.id}.jpg"'
        )
    finally:
        app.dependency_overrides.clear()
