"""GET /status per reference library: status, budget, Apple pause, cache (RM7c).

Synthetic values only; the whole JSON response is scanned for anything that must not leak.
"""

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_display_failures,
    get_display_image_cache,
    get_library_repository,
    get_photo_service,
    get_reference_sync_state,
    get_request_budget,
    get_settings,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import Library, Photo, ReferenceSource
from frameflow.providers import ReferenceState
from frameflow.security import LinkCipher
from frameflow.services.reference_fetch import ApplePause, get_apple_pause
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository, initialize_database
from frameflow.workers import ReferenceSyncState

pytestmark = pytest.mark.unit

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # synthetic
LINK_TOKEN = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
ANON_TOKEN = "SYNTHANONTOKEN9876543210"  # noqa: S105 - synthetic
ASSET_ID = "SYNTHASSETID-0001"
ADMIN_TOKEN = "SYNTHADMINTOKEN-not-real"  # noqa: S105 - synthetic
SS_TOKEN = "B0SYNTHETICTOKEN_SYNTH"  # noqa: S105 - synthetic legacy shared album token
SS_HOST = "p42-sharedstreams.icloud.com"
SS_CTAG = "SYNTH-CTAG-0001"


class _Photos:
    def list_photos(self, library_id: str) -> list[Photo]:
        return []


class _Clock:
    def __init__(self) -> None:
        self.mono = 1000.0
        self.wall = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    clock = _Clock()
    connection = initialize_database(tmp_path / "status.db")
    repository = LibraryRepository(connection)
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    repository.add_reference(
        Library(
            id="smiths",
            name="Smiths",
            provider="ck",
            link_token_enc=cipher.encrypt("smiths", LINK_TOKEN),
        ),
        10,
    )
    repository.set_status("smiths", "degraded", "link_revoked")
    repository.add_reference(
        Library(
            id="streams",
            name="Streams",
            provider="ss",
            link_token_enc=cipher.encrypt("streams", SS_TOKEN),
        ),
        10,
    )
    connection.execute(
        "UPDATE libraries SET provider_state = ? WHERE id = 'streams'",
        (ReferenceState(partition_host=SS_HOST, sync_token=SS_CTAG).to_json(),),
    )
    connection.commit()

    cache = DisplayImageCache(tmp_path / "generated", max_edge=1920)
    for index, size in ((1, 100), (2, 250)):
        photo = Photo(
            id=f"ck-{index:02x}" + "ab" * 30,
            library_id="smiths",
            source=ReferenceSource("ck", ASSET_ID),
        )
        cache.store(photo, b"x" * size)

    budget = RequestBudget(120, 600, monotonic=lambda: clock.mono)
    for _ in range(7):
        budget.record("smiths")
    budget.record("other")
    pause = ApplePause(monotonic=lambda: clock.mono, wall=lambda: clock.wall)
    pause.pause_for(90, reason="throttled")

    settings = Settings(photo_library=str(tmp_path), link_key=None)
    app.dependency_overrides[get_photo_service] = lambda: _Photos()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_library_repository] = lambda: repository
    app.dependency_overrides[get_reference_sync_state] = lambda: ReferenceSyncState()
    app.dependency_overrides[get_display_failures] = lambda: DisplayFailures()
    app.dependency_overrides[get_request_budget] = lambda: budget
    app.dependency_overrides[get_apple_pause] = lambda: pause
    app.dependency_overrides[get_display_image_cache] = lambda: cache
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        connection.close()


def _libraries(client: TestClient) -> dict[str, dict[str, object]]:
    response = client.get("/status")
    assert response.status_code == 200
    return {entry["id"]: entry for entry in response.json()["libraries"]}


def test_reference_library_reports_status_budget_pause_and_cache(client: TestClient) -> None:
    smiths = _libraries(client)["smiths"]

    assert smiths["status"] == "degraded"
    assert smiths["status_detail"] == "link_revoked"
    assert smiths["reference"] == {
        "budget_library_used": 7,
        "budget_library_limit": 120,
        "budget_global_used": 8,
        "budget_global_limit": 600,
        "apple_paused_until": (
            datetime(2026, 12, 13, 18, 0, tzinfo=UTC) + timedelta(seconds=90)
        ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cache_bytes": 350,
        "cache_files": 2,
    }


def test_legacy_shared_album_library_reports_the_same_reference_fields(
    client: TestClient,
) -> None:
    libraries = _libraries(client)
    streams = libraries["streams"]

    assert (streams["provider"], streams["status"]) == ("ss", "ok")
    reference, ck_reference = streams["reference"], libraries["smiths"]["reference"]
    assert isinstance(reference, dict) and isinstance(ck_reference, dict)
    assert reference.keys() == ck_reference.keys()
    assert (reference["budget_library_used"], reference["budget_global_used"]) == (0, 8)
    assert (reference["cache_bytes"], reference["cache_files"]) == (0, 0)


def test_default_library_has_no_reference_fields(client: TestClient) -> None:
    default = _libraries(client)["default"]

    assert default["reference"] is None


def test_no_pause_reports_null_and_empty_cache_reports_zero(
    client: TestClient, tmp_path: Path
) -> None:
    app.dependency_overrides[get_apple_pause] = lambda: ApplePause()
    app.dependency_overrides[get_display_image_cache] = lambda: DisplayImageCache(
        tmp_path / "empty", max_edge=1920
    )

    reference = _libraries(client)["smiths"]["reference"]

    assert isinstance(reference, dict)
    assert reference["apple_paused_until"] is None
    assert (reference["cache_bytes"], reference["cache_files"]) == (0, 0)


def test_response_holds_no_link_token_key_anon_token_or_asset_id(client: TestClient) -> None:
    response = client.get("/status")

    assert response.status_code == 200
    for forbidden in (
        LINK_TOKEN,
        KEY_B64,
        "KEYSYNTH",
        ANON_TOKEN,
        ASSET_ID,
        ADMIN_TOKEN,
        SS_TOKEN,
        SS_HOST,
        SS_CTAG,
        "sharedstreams",
        "https://",
        "link_token",
        "provider_state",
    ):
        assert forbidden not in response.text
