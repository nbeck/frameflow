"""End-to-end duplicate content (#114): POST /sync succeeds and /status reports the copy."""

from collections.abc import Generator
from pathlib import Path
from shutil import copyfile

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


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    root.mkdir()
    Image.new("RGB", (64, 48), color=(200, 30, 30)).save(root / "IMG_0412.jpg", format="JPEG")
    copyfile(root / "IMG_0412.jpg", root / "IMG_0412 copy.jpg")
    Image.new("RGB", (64, 48), color=(30, 30, 200)).save(root / "IMG_0413.jpg", format="JPEG")
    return root


@pytest.fixture
def client(tmp_path: Path, library: Path) -> Generator[TestClient, None, None]:
    database = initialize_database(tmp_path / "frameflow.db")
    repository = PhotoRepository(database)
    state = SyncState()
    scheduler = ScanScheduler(
        scanner=PhotoScanner(
            provider=LocalFileProvider(library_id="default", root_path=library),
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

    app.dependency_overrides[get_scan_scheduler] = lambda: scheduler
    app.dependency_overrides[get_sync_state] = lambda: state
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(photo_library=str(library))

    yield TestClient(app)

    app.dependency_overrides.clear()
    database.close()


def test_sync_with_duplicate_succeeds_and_status_reports_it(
    client: TestClient, library: Path
) -> None:
    for _ in range(2):
        sync = client.post("/sync")
        assert sync.status_code == 200
        assert sync.json()["photos_processed"] == 2

    status = client.get("/status").json()
    assert status["photo_count"] == 2
    assert status["last_sync_completed_at"] is not None
    assert status["last_sync_photos_skipped"] == 1
    assert status["last_sync_skipped_files"] == [
        {
            "source_path": str(library / "IMG_0412 copy.jpg"),
            "error": f"DuplicateContent: same content as {library / 'IMG_0412.jpg'}",
        }
    ]

    photos = client.get("/photos").json()
    assert sorted(Path(p["source_path"]).name for p in photos) == ["IMG_0412.jpg", "IMG_0413.jpg"]
