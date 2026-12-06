"""Tests for FastAPI lifespan SyncLoop wiring."""

import base64
import hashlib
import logging
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from frameflow.api.app import app
from frameflow.config import ConfigurationError, Settings
from frameflow.security import LinkCipher
from frameflow.storage import initialize_database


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


# --- Stored album links (ADR-0014) ------------------------------------------------------

_KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
_OTHER_KEY_B64 = "T1RIRVJLRVlPVEhFUktFWU9USEVSS0VZT1RIRVJLRVk="  # b"OTHERKEY" * 4
_TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic


def _reference_database(tmp_path: Path, *, with_link: bool = True) -> sqlite3.Connection:
    connection = initialize_database(tmp_path / "frameflow.db")
    blob = LinkCipher(base64.b64decode(_KEY_B64)).encrypt("smiths", _TOKEN) if with_link else None
    connection.execute(
        "INSERT INTO libraries (id, name, provider, link_token_enc) VALUES (?, ?, 'ck', ?)",
        ("smiths", "Smiths", blob),
    )
    connection.commit()
    return connection


def _start_with(
    monkeypatch: pytest.MonkeyPatch, connection: sqlite3.Connection, key: str | None
) -> None:
    settings = Settings(
        photo_library="/fake/photos", link_key=None if key is None else SecretStr(key)
    )
    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: settings)
    monkeypatch.setattr("frameflow.api.app.validate_settings", lambda s: None)
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: connection)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", _cache_moving_nothing)


@pytest.mark.integration
def test_lifespan_refuses_reference_library_without_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connection = _reference_database(tmp_path)
    _start_with(monkeypatch, connection, None)

    with (
        pytest.raises(ConfigurationError, match="FRAMEFLOW_LINK_KEY is required: 1 reference"),
        TestClient(app),
    ):
        pass
    connection.close()


@pytest.mark.integration
def test_lifespan_refuses_wrong_key_naming_the_library(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connection = _reference_database(tmp_path)
    _start_with(monkeypatch, connection, _OTHER_KEY_B64)

    with pytest.raises(ConfigurationError, match="smiths") as excinfo, TestClient(app):
        pass
    for secret in (_TOKEN, _KEY_B64, _OTHER_KEY_B64):
        assert secret not in str(excinfo.value)
    connection.close()


@pytest.mark.integration
def test_lifespan_refuses_reference_library_with_no_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connection = _reference_database(tmp_path, with_link=False)
    _start_with(monkeypatch, connection, _KEY_B64)

    with pytest.raises(ConfigurationError, match="has no stored link"), TestClient(app):
        pass
    connection.close()


@pytest.mark.integration
def test_lifespan_starts_with_the_right_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    connection = _reference_database(tmp_path)
    _start_with(monkeypatch, connection, _KEY_B64)
    caplog.set_level(logging.DEBUG)

    with TestClient(app):
        pass

    assert "reference libraries=1, stored links verified" in caplog.text
    for secret in (_TOKEN, _KEY_B64):
        assert secret not in caplog.text
    connection.close()


@pytest.mark.integration
def test_lifespan_local_only_needs_no_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    connection = initialize_database(tmp_path / "frameflow.db")
    _start_with(monkeypatch, connection, None)
    caplog.set_level(logging.INFO)

    with TestClient(app):
        pass

    assert "stored links verified" not in caplog.text
    connection.close()


# --- Display sources (RM4b) -----------------------------------------------------------

_ENV_DISPLAY = "ENVDISPLAYSYNTH" + "e" * 32


def _start_with_displays(
    monkeypatch: pytest.MonkeyPatch, connection: sqlite3.Connection, display_tokens: str | None
) -> None:
    settings = Settings(
        photo_library="/fake/photos",
        link_key=SecretStr(_KEY_B64),
        auth_disabled=False,
        admin_token=SecretStr("ADMINSYNTH" + "a" * 32),
        display_tokens=None if display_tokens is None else SecretStr(display_tokens),
    )
    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: settings)
    monkeypatch.setattr("frameflow.api.app.validate_settings", lambda s: None)
    monkeypatch.setattr("frameflow.api.app.get_database_connection", lambda: connection)
    monkeypatch.setattr("frameflow.api.app.get_display_image_cache", _cache_moving_nothing)


def _add_table_display(connection: sqlite3.Connection, display_id: str) -> None:
    connection.execute(
        "INSERT INTO displays (display_id, library_id, token_sha256) VALUES (?, 'smiths', ?)",
        (display_id, hashlib.sha256(display_id.encode()).hexdigest()),
    )
    connection.commit()


@pytest.mark.integration
def test_lifespan_refuses_a_display_id_in_both_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """R13: the error names the ID, never a token."""

    connection = _reference_database(tmp_path)
    _add_table_display(connection, "kitchen")
    _start_with_displays(monkeypatch, connection, f"kitchen={_ENV_DISPLAY}")

    with (
        pytest.raises(ConfigurationError, match="'kitchen' is in both") as excinfo,
        TestClient(app),
    ):
        pass
    assert _ENV_DISPLAY not in str(excinfo.value)
    connection.close()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("env_tokens", "table_ids", "line", "warns"),
    [
        pytest.param(None, [], "displays=0 (env=0, table=0)", True, id="none"),
        pytest.param(f"kitchen={_ENV_DISPLAY}", [], "displays=1 (env=1, table=0)", False, id="env"),
        pytest.param(None, ["smiths-hall"], "displays=1 (env=0, table=1)", False, id="table"),
        pytest.param(
            f"kitchen={_ENV_DISPLAY}",
            ["smiths-hall", "smiths-den"],
            "displays=3 (env=1, table=2)",
            False,
            id="both",
        ),
    ],
)
def test_lifespan_logs_display_counts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    env_tokens: str | None,
    table_ids: list[str],
    line: str,
    warns: bool,
) -> None:
    """B9: one count line; the no-tokens warning only when both sources are empty."""

    connection = _reference_database(tmp_path)
    for display_id in table_ids:
        _add_table_display(connection, display_id)
    _start_with_displays(monkeypatch, connection, env_tokens)
    caplog.set_level(logging.INFO)

    with TestClient(app):
        pass

    assert f"auth=enabled {line}" in caplog.text
    assert ("No display tokens configured" in caplog.text) is warns
    assert _ENV_DISPLAY not in caplog.text
    connection.close()
