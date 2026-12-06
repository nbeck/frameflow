"""End-to-end HEIC ingestion: discovery, sync, /status, /photos and thumbnails."""

import io
from collections.abc import Callable, Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_photo_service,
    get_scan_scheduler,
    get_settings,
    get_sync_state,
)
from frameflow.config import Settings
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers.local import LocalFileProvider
from frameflow.rotation import RotationEngine
from frameflow.scanning import PhotoScanner, ScanScheduler, SyncState
from frameflow.services import PhotoService, PhotoSynchronizer
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.integration

HeicFactory = Callable[[Path, tuple[int, int]], Path]


@pytest.fixture
def heic_library(
    tmp_path: Path,
    make_heic: HeicFactory,
    make_header_damaged_heic: HeicFactory,
) -> Path:
    library = tmp_path / "library"
    library.mkdir()
    make_heic(library / "IMG_0001.HEIC", (640, 480))
    make_heic(library / "IMG_0002.heif", (480, 640))
    make_header_damaged_heic(library / "IMG_0003.HEIC", (640, 480))
    return library


@pytest.fixture
def client(tmp_path: Path, heic_library: Path) -> Generator[TestClient, None, None]:
    database = initialize_database(tmp_path / "frameflow.db")
    repository = PhotoRepository(database)
    state = SyncState()
    scheduler = ScanScheduler(
        scanner=PhotoScanner(
            provider=LocalFileProvider(library_id="default", root_path=heic_library),
            synchronizer=PhotoSynchronizer(
                repository=repository, extractor=MetadataExtractor(), library_id="default"
            ),
        ),
        sync_state=state,
    )
    service = PhotoService(
        photo_repository=repository,
        history_repository=RotationHistoryRepository(database),
        selection_service=PhotoSelectionService(RotationEngine()),
    )
    settings = Settings(photo_library=str(heic_library))

    app.dependency_overrides[get_scan_scheduler] = lambda: scheduler
    app.dependency_overrides[get_sync_state] = lambda: state
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: settings

    yield TestClient(app)

    app.dependency_overrides.clear()
    database.close()


def test_heic_photos_sync_and_unreadable_file_is_reported(
    client: TestClient, heic_library: Path
) -> None:
    sync = client.post("/sync")
    assert sync.status_code == 200
    assert sync.json()["photos_processed"] == 2

    status = client.get("/status").json()
    assert status["photo_count"] == 2
    assert status["last_sync_photos_processed"] == 2
    assert status["last_sync_photos_skipped"] == 1
    assert status["last_sync_skipped_files"] == [
        {
            "source_path": str(heic_library / "IMG_0003.HEIC"),
            "error": "UnidentifiedImageError",
        }
    ]

    photos = client.get("/photos").json()
    assert sorted(Path(p["source_path"]).name for p in photos) == [
        "IMG_0001.HEIC",
        "IMG_0002.heif",
    ]


def test_heic_thumbnail_is_jpeg_after_sync(client: TestClient) -> None:
    client.post("/sync")
    photos = client.get("/photos").json()

    for photo in photos:
        response = client.get(f"/photos/{photo['id']}/thumbnail")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(response.content)) as thumbnail:
            assert thumbnail.format == "JPEG"
            assert max(thumbnail.size) == 400
