"""Kill switch FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0 (RM7b): caches go, data stays, 503 on a display.

Every test runs once per reference provider (ck and ss). Synthetic values only; no network and
no Apple call.
"""

import base64
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

import frameflow.api.dependencies as dependencies
from frameflow.api.app import _prepare_reference_caches, app
from frameflow.api.dependencies import (
    get_display_library_id,
    get_photo_service,
    get_reference_fetcher,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import Library
from frameflow.history import RotationHistoryRepository
from frameflow.rotation import RotationEngine
from frameflow.security import LinkCipher
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import LibraryRepository, PhotoRepository, initialize_database
from frameflow.workers import reference_worker_decision

pytestmark = pytest.mark.integration

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRETS = {"ck": "SYNTHLINKTOKEN0123456789", "ss": "B0SYNTHETICTOKEN_SYNTH"}  # synthetic


def _settings(tmp_path: Path, cap: int) -> Settings:
    return Settings(
        photo_library=str(tmp_path / "library"),
        generated_path=str(tmp_path / "generated"),
        reference_sync_enabled=True,
        link_key=SecretStr(KEY_B64),
        max_reference_libraries=cap,
    )


@dataclass
class Env:
    tmp_path: Path
    cache: DisplayImageCache
    database: sqlite3.Connection
    provider: str

    @property
    def photo_id(self) -> str:
        return f"{self.provider}-aa11"


@pytest.fixture(params=["ck", "ss"])
def env(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Env]:
    provider: str = request.param
    database = initialize_database(tmp_path / "frameflow.db")
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    repository = LibraryRepository(database)
    repository.add_reference(
        Library(
            id="family",
            name="Family",
            provider=provider,
            link_token_enc=cipher.encrypt("family", SECRETS[provider]),
        ),
        10,
    )
    database.execute(
        "INSERT INTO photos (library_id, source_path, file_size, width, height, image_format,"
        " modified_at, content_hash, available, provider_asset_id)"
        " VALUES ('family', NULL, 0, 0, 0, '', '', ?, 1, 'asset-1')",
        (f"{provider}-aa11",),
    )
    database.execute(
        "INSERT INTO photo_history (photo_id, client_name) VALUES (?, 'tv')",
        (f"{provider}-aa11",),
    )
    database.commit()
    cache = DisplayImageCache(tmp_path / "generated", 1920)
    yield Env(tmp_path, cache, database, provider)
    app.dependency_overrides.clear()
    database.close()


def _cache_file(cache: DisplayImageCache, library_id: str, photo_id: str) -> Path:
    path = cache._directory / library_id / "aa" / f"{photo_id}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"synthetic")
    return path


def test_startup_removes_reference_caches_only_and_keeps_all_data(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tmp_path, cache, database = env.tmp_path, env.cache, env.database
    monkeypatch.setattr(dependencies, "get_display_image_cache", lambda: cache)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", lambda: cache)
    family = _cache_file(cache, "family", env.photo_id)
    local = _cache_file(cache, "default", env.photo_id)
    caplog.set_level(logging.INFO)

    _prepare_reference_caches(_settings(tmp_path, 0), database)

    assert not family.parent.parent.exists()
    assert local.exists()
    stored = LibraryRepository(database).get("family")
    assert stored is not None and stored.link_token_enc and stored.status == "ok"
    assert (
        database.execute("SELECT COUNT(*) FROM photos WHERE library_id='family'").fetchone()[0] == 1
    )
    assert database.execute("SELECT COUNT(*) FROM photo_history").fetchone()[0] == 1
    info = [r.getMessage() for r in caplog.records if "reference mode is off" in r.getMessage()]
    assert len(info) == 1 and "removed 1 reference cache folder" in info[0]
    assert SECRETS[env.provider] not in caplog.text


def test_no_fetcher_and_no_worker_with_the_kill_switch(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path = env.tmp_path
    monkeypatch.setattr(dependencies, "get_settings", lambda: _settings(tmp_path, 0))
    assert get_reference_fetcher.__wrapped__() is None  # the uncached function
    assert reference_worker_decision(_settings(tmp_path, 0), 1)[0] is False


def test_display_gets_503_with_retry_after_300(
    env: Env,
) -> None:
    cache, database = env.cache, env.database
    service = PhotoService(
        photo_repository=PhotoRepository(database),
        history_repository=RotationHistoryRepository(database),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=cache,
        display_failures=DisplayFailures(),
        reference_fetcher=None,  # what get_reference_fetcher returns under the kill switch
    )
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_display_library_id] = lambda: "family"

    response = TestClient(app).get("/displays/tv/photo")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "300"


def test_raising_the_cap_again_resumes_polling_without_re_entering_links(
    env: Env,
) -> None:
    tmp_path, database = env.tmp_path, env.database
    count = len(LibraryRepository(database).reference_libraries())

    assert reference_worker_decision(_settings(tmp_path, 0), count)[0] is False
    assert reference_worker_decision(_settings(tmp_path, 10), count) == (True, "enabled")
    stored = LibraryRepository(database).get("family")
    assert stored is not None and stored.link_token_enc  # the link was never removed
