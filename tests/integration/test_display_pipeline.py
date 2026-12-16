"""End-to-end display JPEGs: real provider, sync, cache and API (synthetic images only)."""

import hashlib
import io
import shutil
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_display_failures,
    get_photo_service,
    get_scan_scheduler,
    get_settings,
    get_sync_state,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers.local import LocalFileProvider
from frameflow.rotation import RotationEngine
from frameflow.scanning import PhotoScanner, ScanScheduler, SyncState
from frameflow.services import PhotoService, PhotoSynchronizer
from frameflow.services.display_repeat import DisplayRepeatWindow
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.integration

HeicFactory = Callable[[Path, tuple[int, int]], Path]


@dataclass
class Pipeline:
    client: TestClient
    library: Path
    generated: Path
    history: RotationHistoryRepository


@pytest.fixture
def library(tmp_path: Path) -> Path:
    path = tmp_path / "library"
    path.mkdir()
    return path


@pytest.fixture
def pipeline(tmp_path: Path, library: Path) -> Generator[Pipeline, None, None]:
    database = initialize_database(tmp_path / "frameflow.db")
    repository = PhotoRepository(database)
    history = RotationHistoryRepository(database)
    generated = tmp_path / "generated"
    state = SyncState()
    failures = DisplayFailures()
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
        history_repository=history,
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=DisplayImageCache(root=generated, max_edge=1920),
        display_failures=failures,
    )
    settings = Settings(photo_library=str(library), generated_path=str(generated))

    app.dependency_overrides[get_scan_scheduler] = lambda: scheduler
    app.dependency_overrides[get_sync_state] = lambda: state
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_display_failures] = lambda: failures

    yield Pipeline(TestClient(app), library, generated, history)

    app.dependency_overrides.clear()
    database.close()


def _fingerprint(library: Path) -> dict[str, tuple[str, int, int]]:
    return {
        path.name: (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )
        for path in sorted(library.iterdir())
    }


def _mixed_library(
    library: Path, make_heic: HeicFactory, make_data_truncated_heic: HeicFactory
) -> None:
    make_heic(library / "IMG_0001.HEIC", (2400, 1800))
    Image.new("RGB", (4000, 3000), (10, 120, 60)).save(library / "big.png")
    Image.new("RGB", (640, 480), (200, 30, 30)).save(library / "small.webp")
    Image.new("RGB", (3000, 4000), (30, 30, 200)).save(library / "tall.jpg")
    make_data_truncated_heic(library / "truncated.heic", (640, 480))


def _jpeg_size(content: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(content)) as image:
        assert image.format == "JPEG"
        return image.size


def test_every_format_is_served_as_capped_jpeg_and_originals_are_untouched(
    pipeline: Pipeline, make_heic: HeicFactory, make_data_truncated_heic: HeicFactory
) -> None:
    _mixed_library(pipeline.library, make_heic, make_data_truncated_heic)
    before = _fingerprint(pipeline.library)
    assert pipeline.client.post("/sync").json()["photos_processed"] == 5

    served: dict[str, tuple[int, int]] = {}
    for _ in range(8):
        response = pipeline.client.get("/displays/kitchen/photo")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store, max-age=0"
        served[response.headers["x-photo-id"]] = _jpeg_size(response.content)

    # Four decodable photos rotate; the truncated HEIC is never served.
    assert len(served) == 4
    assert all(max(size) <= 1920 for size in served.values())
    assert sorted(served.values()) == [(640, 480), (1440, 1920), (1920, 1440), (1920, 1440)]

    assert _fingerprint(pipeline.library) == before
    status = pipeline.client.get("/status").json()
    assert status["display_failures"] == [
        {
            "photo_id": status["display_failures"][0]["photo_id"],
            "source_path": str(pipeline.library / "truncated.heic"),
            "error": "ValueError",
        }
    ]
    assert len(list(pipeline.generated.rglob("*.jpg"))) == 4


def test_deleting_generated_files_only_costs_regeneration(pipeline: Pipeline) -> None:
    Image.new("RGB", (2400, 1600), (1, 2, 3)).save(pipeline.library / "a.png")
    Image.new("RGB", (800, 600), (4, 5, 6)).save(pipeline.library / "b.png")
    pipeline.client.post("/sync")

    first = [pipeline.client.get("/displays/kitchen/photo") for _ in range(2)]
    shutil.rmtree(pipeline.generated)
    second = [pipeline.client.get("/displays/kitchen/photo") for _ in range(2)]

    assert all(response.status_code == 200 for response in first + second)
    assert [r.headers["x-photo-id"] for r in second] == [r.headers["x-photo-id"] for r in first]
    assert [_jpeg_size(r.content) for r in second] == [_jpeg_size(r.content) for r in first]
    assert len(list(pipeline.generated.rglob("*.jpg"))) == 2


def test_a_second_request_inside_the_repeat_window_gets_the_same_jpeg(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    # #177: a display that asks twice per refresh gets one photo and one history row.
    Image.new("RGB", (640, 480), (1, 2, 3)).save(pipeline.library / "a.png")
    Image.new("RGB", (640, 480), (4, 5, 6)).save(pipeline.library / "b.png")
    pipeline.client.post("/sync")
    database = initialize_database(tmp_path / "frameflow.db")
    history = RotationHistoryRepository(database)
    service = PhotoService(
        photo_repository=PhotoRepository(database),
        history_repository=history,
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=DisplayImageCache(root=pipeline.generated, max_edge=1920),
        repeat_window=DisplayRepeatWindow(10),
    )
    app.dependency_overrides[get_photo_service] = lambda: service
    try:
        responses = [pipeline.client.get("/displays/kitchen/photo") for _ in range(2)]
    finally:
        database.close()

    assert [r.status_code for r in responses] == [200, 200]
    assert responses[0].content == responses[1].content
    assert responses[0].headers["x-photo-id"] == responses[1].headers["x-photo-id"]
    assert len(pipeline.history.recent_for_client("default", "kitchen")) == 1


def test_missing_file_is_skipped_and_next_photo_served(pipeline: Pipeline) -> None:
    Image.new("RGB", (64, 48)).save(pipeline.library / "a-gone.jpg")
    Image.new("RGB", (64, 48), (9, 9, 9)).save(pipeline.library / "b-kept.jpg")
    pipeline.client.post("/sync")
    (pipeline.library / "a-gone.jpg").unlink()

    responses = [pipeline.client.get("/displays/kitchen/photo") for _ in range(2)]

    assert [r.status_code for r in responses] == [200, 200]
    assert len({r.headers["x-photo-id"] for r in responses}) == 1
    assert pipeline.client.get("/status").json()["photo_count"] == 1


def test_only_missing_files_returns_503(pipeline: Pipeline) -> None:
    Image.new("RGB", (64, 48)).save(pipeline.library / "gone.jpg")
    pipeline.client.post("/sync")
    (pipeline.library / "gone.jpg").unlink()

    response = pipeline.client.get("/displays/kitchen/photo")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "300"


def test_only_undecodable_photo_returns_503_and_is_reported(
    pipeline: Pipeline, make_data_truncated_heic: HeicFactory
) -> None:
    make_data_truncated_heic(pipeline.library / "truncated.heic", (640, 480))
    pipeline.client.post("/sync")

    response = pipeline.client.get("/displays/kitchen/photo")

    assert response.status_code == 503
    failures = pipeline.client.get("/status").json()["display_failures"]
    assert [f["source_path"] for f in failures] == [str(pipeline.library / "truncated.heic")]
    assert pipeline.history.recent_for_client("default", "kitchen") == []


def test_photos_next_skips_missing_file_and_serves_original(pipeline: Pipeline) -> None:
    Image.new("RGB", (64, 48)).save(pipeline.library / "a-gone.png")
    Image.new("RGB", (64, 48), (9, 9, 9)).save(pipeline.library / "b-kept.png")
    pipeline.client.post("/sync")
    (pipeline.library / "a-gone.png").unlink()

    response = pipeline.client.get("/photos/next", params={"client_id": "legacy"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert not pipeline.generated.exists()


def test_edited_photo_is_served_with_new_id_and_new_pixels(pipeline: Pipeline) -> None:
    # #116: editing a displayed photo in place must not serve the old display JPEG.
    path = pipeline.library / "a.jpg"
    Image.new("RGB", (400, 300), (250, 0, 0)).save(path)
    pipeline.client.post("/sync")
    before = pipeline.client.get("/displays/kitchen/photo")

    Image.new("RGB", (300, 400), (0, 0, 250)).save(path)
    assert pipeline.client.post("/sync").json()["photos_processed"] == 1
    after = pipeline.client.get("/displays/kitchen/photo")

    assert before.status_code == after.status_code == 200
    new_id = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before.headers["x-photo-id"] != new_id
    assert after.headers["x-photo-id"] == new_id
    with Image.open(io.BytesIO(after.content)) as image:
        assert image.size == (300, 400)
        pixel = image.convert("RGB").getpixel((150, 200))
        assert isinstance(pixel, tuple)
        assert pixel[2] > 200 and pixel[0] < 50
    status = pipeline.client.get("/status").json()
    assert status["last_sync_photos_skipped"] == 0
    assert status["photo_count"] == 1
