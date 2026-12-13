"""System endpoint tests."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_display_failures,
    get_photo_service,
    get_scan_scheduler,
    get_settings,
    get_sync_state,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures
from frameflow.domain import LocalSource, Photo
from frameflow.scanning import SyncAlreadyRunningError, SyncState
from frameflow.services import SkippedFile


class StubPhotoService:
    """Stub photo service for system endpoint tests."""

    def __init__(self, photos: list[Photo] | None = None) -> None:
        self._photos = photos or []

    def list_photos(self, library_id: str) -> list[Photo]:
        return self._photos

    def get_photo_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        return None

    def get_next_photo(self, library_id: str, client_id: str) -> Photo | None:
        return None


class _StubScheduler:
    def __init__(self, count: int, state: SyncState, completed_at: datetime) -> None:
        self._count = count
        self._state = state
        self._completed_at = completed_at

    def run_once(self) -> int:
        self._state.sync_running = False
        self._state.last_sync_completed_at = self._completed_at
        self._state.last_sync_photos_processed = self._count
        return self._count


class _BusyScheduler:
    def run_once(self) -> int:
        raise SyncAlreadyRunningError("Sync already in progress.")


class _FailingScheduler:
    def run_once(self) -> int:
        raise RuntimeError("scan failed")


def _make_photo(tmp_path: Path, n: int) -> Photo:
    path = tmp_path / f"photo-{n}.jpg"
    path.write_bytes(b"fake")
    return Photo(
        id=f"hash-{n}",
        library_id="default",
        source=LocalSource(path),
        content_hash=f"hash-{n}",
        file_size=4,
        width=100,
        height=100,
        image_format="JPEG",
        modified_at=datetime(2026, 1, n, tzinfo=UTC),
    )


def _override(settings: Settings | None = None, sync_state: SyncState | None = None) -> None:
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService()
    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: settings
    if sync_state is not None:
        app.dependency_overrides[get_sync_state] = lambda: sync_state


def test_status_returns_expected_shape(tmp_path: Path) -> None:
    photos = [_make_photo(tmp_path, 1), _make_photo(tmp_path, 2)]
    settings = Settings(photo_library=str(tmp_path))
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService(photos)
    app.dependency_overrides[get_settings] = lambda: settings

    try:
        client = TestClient(app)
        response = client.get("/status")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["photo_count"] == 2
        assert "library_path" in body
        assert "library_exists" in body
        assert "last_sync_completed_at" in body
        assert "last_sync_photos_processed" in body
        assert "sync_running" in body
    finally:
        app.dependency_overrides.clear()


def test_status_library_exists_true_when_path_exists(tmp_path: Path) -> None:
    settings = Settings(photo_library=str(tmp_path))
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService()
    app.dependency_overrides[get_settings] = lambda: settings

    try:
        client = TestClient(app)
        response = client.get("/status")

        assert response.status_code == 200
        assert response.json()["library_exists"] is True
    finally:
        app.dependency_overrides.clear()


def test_status_library_exists_false_when_path_missing(tmp_path: Path) -> None:
    settings = Settings(photo_library=str(tmp_path / "nonexistent"))
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService()
    app.dependency_overrides[get_settings] = lambda: settings

    try:
        client = TestClient(app)
        response = client.get("/status")

        assert response.status_code == 200
        assert response.json()["library_exists"] is False
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_sync_fields_null_before_first_sync(tmp_path: Path) -> None:
    _override(settings=Settings(photo_library=str(tmp_path)), sync_state=SyncState())

    try:
        body = TestClient(app).get("/status").json()

        assert body["last_sync_completed_at"] is None
        assert body["last_sync_photos_processed"] is None
        assert body["last_sync_photos_skipped"] is None
        assert body["last_sync_skipped_files"] == []
        assert body["sync_running"] is False
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_reflects_completed_sync(tmp_path: Path) -> None:
    completed_at = datetime(2026, 6, 29, 10, 0, 0, tzinfo=UTC)
    state = SyncState(
        last_sync_completed_at=completed_at,
        last_sync_photos_processed=42,
        sync_running=False,
    )
    _override(settings=Settings(photo_library=str(tmp_path)), sync_state=state)

    try:
        body = TestClient(app).get("/status").json()

        assert body["last_sync_completed_at"] == completed_at.isoformat()
        assert body["last_sync_photos_processed"] == 42
        assert body["sync_running"] is False
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_reports_skipped_files(tmp_path: Path) -> None:
    skipped_path = tmp_path / "IMG_0001.HEIC"
    state = SyncState(
        last_sync_completed_at=datetime(2026, 6, 29, 10, 0, 0, tzinfo=UTC),
        last_sync_photos_processed=3,
        last_sync_photos_skipped=1,
        last_sync_skipped_files=[
            SkippedFile(source_path=skipped_path, error="UnidentifiedImageError")
        ],
    )
    _override(settings=Settings(photo_library=str(tmp_path)), sync_state=state)

    try:
        body = TestClient(app).get("/status").json()

        assert body["last_sync_photos_processed"] == 3
        assert body["last_sync_photos_skipped"] == 1
        assert body["last_sync_skipped_files"] == [
            {"source_path": str(skipped_path), "error": "UnidentifiedImageError"}
        ]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_sync_running_true_while_syncing(tmp_path: Path) -> None:
    state = SyncState(sync_running=True)
    _override(settings=Settings(photo_library=str(tmp_path)), sync_state=state)

    try:
        body = TestClient(app).get("/status").json()

        assert body["sync_running"] is True
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_sync_returns_200_with_correct_fields(tmp_path: Path) -> None:
    completed_at = datetime(2026, 6, 29, 12, 0, 0, tzinfo=UTC)
    state = SyncState()

    stub_scheduler = _StubScheduler(count=5, state=state, completed_at=completed_at)
    app.dependency_overrides[get_scan_scheduler] = lambda: stub_scheduler
    app.dependency_overrides[get_sync_state] = lambda: state

    try:
        response = TestClient(app).post("/sync")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["photos_processed"] == 5
        assert body["sync_completed_at"] == completed_at.isoformat()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_sync_returns_409_when_already_running() -> None:
    app.dependency_overrides[get_scan_scheduler] = lambda: _BusyScheduler()

    try:
        response = TestClient(app).post("/sync")

        assert response.status_code == 409
        assert "already in progress" in response.json()["detail"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_sync_returns_500_when_state_not_updated_after_run() -> None:
    class _StatelessScheduler:
        def run_once(self) -> int:
            return 3

    state = SyncState()  # last_sync_completed_at remains None
    app.dependency_overrides[get_scan_scheduler] = lambda: _StatelessScheduler()
    app.dependency_overrides[get_sync_state] = lambda: state

    try:
        response = TestClient(app).post("/sync")

        assert response.status_code == 500
        assert response.json() == {"detail": "Sync completed but state could not be read."}
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_sync_returns_500_on_unexpected_scheduler_exception() -> None:
    state = SyncState()
    app.dependency_overrides[get_scan_scheduler] = lambda: _FailingScheduler()
    app.dependency_overrides[get_sync_state] = lambda: state

    try:
        response = TestClient(app).post("/sync")

        assert response.status_code == 500
        assert response.json() == {"detail": "Sync failed unexpectedly."}
    finally:
        app.dependency_overrides.clear()


def test_config_returns_safe_fields() -> None:
    settings = Settings(
        photo_library="/photos",
        environment="development",
        log_level="INFO",
    )
    app.dependency_overrides[get_settings] = lambda: settings

    try:
        client = TestClient(app)
        response = client.get("/config")

        assert response.status_code == 200
        body = response.json()
        assert body["library_path"] == "/photos"
        assert body["environment"] == "development"
        assert body["log_level"] == "INFO"
        assert isinstance(body["supported_extensions"], list)
        assert ".jpg" in body["supported_extensions"]
    finally:
        app.dependency_overrides.clear()


def test_config_excludes_internal_runtime_fields() -> None:
    app.dependency_overrides[get_settings] = lambda: Settings()

    try:
        client = TestClient(app)
        response = client.get("/config")

        assert response.status_code == 200
        body = response.json()
        assert "database_path" not in body
        assert "host" not in body
        assert "port" not in body
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_display_failures_empty_by_default(tmp_path: Path) -> None:
    _override(settings=Settings(photo_library=str(tmp_path)))
    app.dependency_overrides[get_display_failures] = DisplayFailures

    try:
        body = TestClient(app).get("/status").json()
        assert body["display_failures"] == []
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_lists_display_failures_for_photos_still_in_library(tmp_path: Path) -> None:
    present = _make_photo(tmp_path, 1)
    removed = _make_photo(tmp_path, 2)
    failures = DisplayFailures()
    failures.record(present, "ValueError")
    failures.record(removed, "OSError")
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService([present])
    app.dependency_overrides[get_settings] = lambda: Settings(photo_library=str(tmp_path))
    app.dependency_overrides[get_display_failures] = lambda: failures

    try:
        body = TestClient(app).get("/status").json()
        assert body["display_failures"] == [
            {"photo_id": "hash-1", "source_path": str(present.source_path), "error": "ValueError"}
        ]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.unit
def test_status_and_config_never_include_the_link_key(tmp_path: Path) -> None:
    from pydantic import SecretStr

    key = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # synthetic
    _override(settings=Settings(photo_library=str(tmp_path), link_key=SecretStr(key)))

    try:
        client = TestClient(app)
        for path in ("/status", "/config"):
            response = client.get(path)
            assert response.status_code == 200
            assert key not in response.text
            assert "link_key" not in response.text
    finally:
        app.dependency_overrides.clear()


# --- /status libraries section (RM5c) ---------------------------------------------------


@pytest.mark.unit
def test_status_lists_libraries_without_links_tokens_or_asset_ids(tmp_path: Path) -> None:
    import base64
    import sqlite3

    from frameflow.api.dependencies import get_library_repository, get_reference_sync_state
    from frameflow.domain import Library
    from frameflow.security import LinkCipher
    from frameflow.services import ReferenceSyncOutcome, ReferenceSyncResult
    from frameflow.storage import LibraryRepository, initialize_database
    from frameflow.workers import ReferenceSyncState

    token = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
    asset_id = "SYNTHASSETID-0001"
    cipher = LinkCipher(base64.b64decode("S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="))
    connection: sqlite3.Connection = initialize_database(tmp_path / "libraries.db")
    repository = LibraryRepository(connection)
    repository.add_reference(
        Library(
            id="test", name="test", provider="ck", link_token_enc=cipher.encrypt("test", token)
        ),
        10,
    )
    connection.execute(
        "INSERT INTO photos (library_id, source_path, file_size, width, height, image_format,"
        " modified_at, content_hash, available, provider_asset_id)"
        " VALUES ('test', NULL, 0, 0, 0, '', '', 'ck-synthetic', 1, ?)",
        (asset_id,),
    )
    connection.commit()
    state = ReferenceSyncState()
    finished = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    state.record(
        "test",
        ReferenceSyncOutcome.APPLIED.value,
        finished,
        ReferenceSyncResult(
            outcome=ReferenceSyncOutcome.APPLIED, skipped_videos=2, skipped_live_video_parts=1
        ),
    )
    _override(settings=Settings(photo_library=str(tmp_path)))
    app.dependency_overrides[get_library_repository] = lambda: repository
    app.dependency_overrides[get_reference_sync_state] = lambda: state

    try:
        response = TestClient(app).get("/status")
        assert response.status_code == 200
        by_id = {entry["id"]: entry for entry in response.json()["libraries"]}
        reference = by_id["test"]
        assert set(reference) == {
            "id",
            "provider",
            "status",
            "status_detail",
            "last_synced_at",
            "photo_count",
            "last_outcome",
            "skipped_videos",
            "skipped_live_video_parts",
            "reference",
        }
        assert reference["provider"] == "ck"
        assert reference["photo_count"] == 1
        assert reference["last_outcome"] == "applied"
        assert reference["skipped_videos"] == 2
        assert reference["skipped_live_video_parts"] == 1
        if "default" in by_id:
            assert by_id["default"]["last_outcome"] is None
            assert by_id["default"]["skipped_videos"] == 0
        for forbidden in (token, asset_id, "https://", "link_token", "provider_state", "zone"):
            assert forbidden not in response.text
    finally:
        app.dependency_overrides.clear()
        connection.close()
