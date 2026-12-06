"""Tests for FastAPI lifespan SyncLoop wiring."""

import logging
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from frameflow.api.app import app
from frameflow.config import Settings


def _settings(sync_enabled: bool) -> Settings:
    return Settings(
        sync_enabled=sync_enabled,
        sync_interval_seconds=300,
        photo_library="/fake/photos",
        database_path="/fake/frameflow.db",
    )


def _cache_moving_nothing() -> MagicMock:
    return MagicMock(move_legacy_files=MagicMock(return_value=0))


@pytest.mark.integration
def test_lifespan_starts_sync_loop_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_loop = MagicMock()
    mock_loop_class = MagicMock(return_value=mock_loop)
    mock_scheduler = MagicMock()

    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: _settings(sync_enabled=True))
    monkeypatch.setattr("frameflow.api.app.validate_settings", lambda s: None)
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: MagicMock())
    monkeypatch.setattr("frameflow.api.app.get_shared_scheduler", lambda s, c: mock_scheduler)
    monkeypatch.setattr("frameflow.api.app.SyncLoop", mock_loop_class)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", _cache_moving_nothing)

    with TestClient(app):
        mock_loop_class.assert_called_once_with(scheduler=mock_scheduler, interval_seconds=300)
        mock_loop.start.assert_called_once()


@pytest.mark.integration
def test_lifespan_does_not_start_sync_loop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_loop_class = MagicMock()

    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: _settings(sync_enabled=False))
    monkeypatch.setattr("frameflow.api.app.validate_settings", lambda s: None)
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: MagicMock())
    monkeypatch.setattr("frameflow.api.app.get_shared_scheduler", lambda s, c: MagicMock())
    monkeypatch.setattr("frameflow.api.app.SyncLoop", mock_loop_class)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", _cache_moving_nothing)

    with TestClient(app):
        mock_loop_class.assert_not_called()


@pytest.mark.integration
def test_lifespan_stops_sync_loop_on_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_loop = MagicMock()
    mock_loop_class = MagicMock(return_value=mock_loop)

    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: _settings(sync_enabled=True))
    monkeypatch.setattr("frameflow.api.app.validate_settings", lambda s: None)
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: MagicMock())
    monkeypatch.setattr("frameflow.api.app.get_shared_scheduler", lambda s, c: MagicMock())
    monkeypatch.setattr("frameflow.api.app.SyncLoop", mock_loop_class)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", _cache_moving_nothing)

    with TestClient(app):
        mock_loop.stop.assert_not_called()

    mock_loop.stop.assert_called_once()


@pytest.mark.integration
def test_lifespan_moves_legacy_cache_files_before_the_sync_loop_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def move_legacy_files() -> int:
        calls.append("move")
        return 3

    cache = MagicMock()
    cache.move_legacy_files.side_effect = move_legacy_files
    mock_loop = MagicMock()
    mock_loop.start.side_effect = lambda: calls.append("sync loop start")

    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: _settings(sync_enabled=True))
    monkeypatch.setattr(
        "frameflow.api.app.validate_settings", lambda s: calls.append("validate_settings")
    )
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: MagicMock())
    monkeypatch.setattr("frameflow.api.app.get_shared_scheduler", lambda s, c: MagicMock())
    monkeypatch.setattr("frameflow.api.app.SyncLoop", MagicMock(return_value=mock_loop))
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", lambda: cache)
    caplog.set_level(logging.INFO, logger="frameflow.api")

    with TestClient(app):
        assert calls == ["validate_settings", "move", "sync loop start"]

    assert "Display cache moved to per-library folders: moved=3" in caplog.text
