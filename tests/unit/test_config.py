from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from frameflow.api.app import app
from frameflow.config import (
    ConfigurationError,
    Settings,
    link_key,
    load_settings,
    parse_display_tokens,
    validate_settings,
)


def test_default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # conftest points FRAMEFLOW_DATABASE_PATH at tmp_path; this test checks the default.
    monkeypatch.delenv("FRAMEFLOW_DATABASE_PATH")
    settings = Settings()

    assert settings.environment == "development"
    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.database_path == "data/frameflow.db"
    assert settings.photo_library == "photos"
    assert settings.log_level == "INFO"
    assert settings.sync_enabled is False
    assert settings.sync_interval_seconds == 300
    assert settings.generated_path == "data/generated"
    assert settings.display_max_edge == 1920


@pytest.mark.unit
def test_sync_interval_seconds_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(sync_interval_seconds=0)


@pytest.mark.unit
def test_display_max_edge_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(display_max_edge=0)


@pytest.mark.unit
@pytest.mark.parametrize("relative", ["", "generated", "nested/generated"])
def test_validate_settings_rejects_generated_path_inside_library(
    tmp_path: Path, relative: str
) -> None:
    settings = Settings(photo_library=str(tmp_path), generated_path=str(tmp_path / relative))

    with pytest.raises(ConfigurationError, match="outside the photo library"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_accepts_generated_path_beside_library(tmp_path: Path) -> None:
    library = tmp_path / "photos"
    library.mkdir()
    # A sibling whose name starts with the library's name is not inside it.
    settings = Settings(
        photo_library=str(library), generated_path=str(tmp_path / "photos-generated")
    )

    validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_rejects_generated_path_that_is_a_file(tmp_path: Path) -> None:
    library = tmp_path / "photos"
    library.mkdir()
    generated = tmp_path / "generated"
    generated.write_text("not a directory")
    settings = Settings(photo_library=str(library), generated_path=str(generated))

    with pytest.raises(ConfigurationError, match="not a directory"):
        validate_settings(settings)


def test_load_settings_returns_settings() -> None:
    settings = load_settings()

    assert isinstance(settings, Settings)


@pytest.mark.unit
def test_validate_settings_valid_config(tmp_path: Path) -> None:
    settings = Settings(
        photo_library=str(tmp_path),
        database_path=str(tmp_path / "db" / "frameflow.db"),
    )
    validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_library_does_not_exist(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent"
    settings = Settings(photo_library=str(missing))

    with pytest.raises(ConfigurationError, match="does not exist"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_library_is_a_file(tmp_path: Path) -> None:
    file_path = tmp_path / "not_a_dir.jpg"
    file_path.write_bytes(b"data")
    settings = Settings(photo_library=str(file_path))

    with pytest.raises(ConfigurationError, match="not a directory"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_db_parent_is_a_file(tmp_path: Path) -> None:
    collision = tmp_path / "collision"
    collision.write_bytes(b"data")
    settings = Settings(
        photo_library=str(tmp_path),
        database_path=str(collision / "frameflow.db"),
    )

    with pytest.raises(ConfigurationError, match="not a directory"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_db_parent_does_not_exist(tmp_path: Path) -> None:
    settings = Settings(
        photo_library=str(tmp_path),
        database_path=str(tmp_path / "new_dir" / "frameflow.db"),
    )
    validate_settings(settings)


@pytest.mark.unit
def test_validate_settings_db_parent_is_existing_directory(tmp_path: Path) -> None:
    db_dir = tmp_path / "data"
    db_dir.mkdir()
    settings = Settings(
        photo_library=str(tmp_path),
        database_path=str(db_dir / "frameflow.db"),
    )
    validate_settings(settings)


@pytest.mark.integration
def test_startup_raises_on_invalid_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_settings = Settings(
        photo_library=str(tmp_path / "nonexistent"),
        database_path=str(tmp_path / "frameflow.db"),
    )
    monkeypatch.setattr("frameflow.api.app.load_settings", lambda: bad_settings)

    with (
        pytest.raises(ConfigurationError, match="does not exist"),
        TestClient(app, raise_server_exceptions=True),
    ):
        pass


# --- Authentication settings (ADR-0011) ------------------------------------------------

_ADMIN = "A" * 43
_KITCHEN = "k" * 43
_OFFICE = "o-" * 20


def _auth_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> Settings:
    monkeypatch.delenv("FRAMEFLOW_AUTH_DISABLED", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(f"FRAMEFLOW_{name.upper()}", value)
    return Settings(photo_library=str(tmp_path))


@pytest.mark.unit
def test_auth_is_enabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_AUTH_DISABLED", raising=False)

    settings = Settings()

    assert settings.auth_disabled is False
    assert settings.admin_token is None
    assert settings.display_tokens is None


@pytest.mark.unit
def test_parse_display_tokens_trims_and_skips_empty_items(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _auth_settings(
        monkeypatch, tmp_path, display_tokens=f" kitchen = {_KITCHEN} ,, office={_OFFICE},"
    )

    assert parse_display_tokens(settings) == {"kitchen": _KITCHEN, "office": _OFFICE}


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["", "  ", ","])
def test_parse_display_tokens_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    assert parse_display_tokens(_auth_settings(monkeypatch, tmp_path, display_tokens=raw)) == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_KITCHEN, "entry 1 is not a display_id=token pair"),
        (f"kit chen={_KITCHEN}", "entry 1 has an invalid display_id"),
        (f"={_KITCHEN}", "entry 1 has an invalid display_id"),
        ("kitchen=short-SECRET", "token for kitchen must be at least 32 characters"),
        (f"kitchen={_KITCHEN[:-1]}!", "token for kitchen must be at least 32 characters"),
        (f"kitchen={_KITCHEN},kitchen={_OFFICE}", "lists display_id kitchen more than once"),
        (f"kitchen={_KITCHEN},office={_KITCHEN}", "token for office is already used"),
    ],
)
def test_parse_display_tokens_rejects_without_echoing_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str, message: str
) -> None:
    settings = _auth_settings(monkeypatch, tmp_path, display_tokens=raw)

    with pytest.raises(ConfigurationError, match=message) as excinfo:
        parse_display_tokens(settings)

    for secret in (_KITCHEN, _KITCHEN[:-1], _OFFICE, "short-SECRET"):
        assert secret not in str(excinfo.value)


@pytest.mark.unit
@pytest.mark.parametrize("admin", [None, "", "   "])
def test_validate_requires_admin_token_when_auth_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, admin: str | None
) -> None:
    env = {} if admin is None else {"admin_token": admin}
    settings = _auth_settings(monkeypatch, tmp_path, **env)

    with pytest.raises(ConfigurationError, match="FRAMEFLOW_ADMIN_TOKEN is required"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_rejects_short_admin_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _auth_settings(monkeypatch, tmp_path, admin_token="short-SECRET")  # noqa: S106

    with pytest.raises(ConfigurationError, match="ADMIN_TOKEN must be at least") as excinfo:
        validate_settings(settings)
    assert "short-SECRET" not in str(excinfo.value)


@pytest.mark.unit
def test_validate_rejects_admin_token_reused_as_display_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _auth_settings(
        monkeypatch, tmp_path, admin_token=_ADMIN, display_tokens=f"kitchen={_ADMIN}"
    )

    with pytest.raises(ConfigurationError, match="must not also be a display token"):
        validate_settings(settings)


@pytest.mark.unit
@pytest.mark.parametrize("env", [{"admin_token": _ADMIN}, {"display_tokens": f"k={_KITCHEN}"}])
def test_validate_rejects_auth_disabled_with_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: dict[str, str]
) -> None:
    settings = _auth_settings(monkeypatch, tmp_path, auth_disabled="true", **env)

    with pytest.raises(ConfigurationError, match="cannot be combined"):
        validate_settings(settings)


@pytest.mark.unit
def test_validate_accepts_tokens_and_hides_them_from_repr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _auth_settings(
        monkeypatch,
        tmp_path,
        admin_token=_ADMIN,
        display_tokens=f"kitchen={_KITCHEN},office={_OFFICE}",
    )

    validate_settings(settings)

    for secret in (_ADMIN, _KITCHEN, _OFFICE):
        assert secret not in repr(settings)
        assert secret not in str(settings.model_dump())


# --- Album link key (ADR-0014) ----------------------------------------------------------

_LINK_KEY = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["", "   "])
def test_empty_link_key_is_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str) -> None:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", raw)
    settings = Settings(photo_library=str(tmp_path))

    assert link_key(settings) is None
    validate_settings(settings)


@pytest.mark.unit
def test_valid_link_key_passes_and_stays_hidden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", _LINK_KEY)
    settings = Settings(photo_library=str(tmp_path))

    validate_settings(settings)

    assert _LINK_KEY not in repr(settings)
    assert _LINK_KEY not in str(settings.model_dump())


@pytest.mark.unit
@pytest.mark.parametrize("raw", [_LINK_KEY[:-4], "not base64 SYNTHETIC!", _LINK_KEY + "QUJD"])
def test_malformed_link_key_fails_validation_without_echo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", raw)
    settings = Settings(photo_library=str(tmp_path))

    with pytest.raises(ConfigurationError, match="FRAMEFLOW_LINK_KEY") as excinfo:
        validate_settings(settings)
    assert raw not in str(excinfo.value)


@pytest.mark.unit
def test_display_repeat_seconds_defaults_to_10(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_DISPLAY_REPEAT_SECONDS", raising=False)

    assert Settings(_env_file=None).display_repeat_seconds == 10  # type: ignore[call-arg]


@pytest.mark.unit
def test_display_repeat_seconds_accepts_zero_and_rejects_negative() -> None:
    assert Settings(display_repeat_seconds=0).display_repeat_seconds == 0
    with pytest.raises(ValidationError):
        Settings(display_repeat_seconds=-1)


@pytest.mark.unit
def test_max_reference_libraries_must_not_be_negative() -> None:
    with pytest.raises(ValidationError):
        Settings(max_reference_libraries=-1)


# --- Reference sync worker settings (RM5c) ----------------------------------------------


@pytest.mark.unit
def test_reference_sync_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_REFERENCE_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS", raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.reference_sync_enabled is False
    assert settings.reference_sync_interval_seconds == 3600


@pytest.mark.unit
def test_reference_cache_max_mb_defaults_to_1024(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_REFERENCE_CACHE_MAX_MB", raising=False)

    assert Settings(_env_file=None).reference_cache_max_mb == 1024  # type: ignore[call-arg]


@pytest.mark.unit
@pytest.mark.parametrize("value", [0, -1])
def test_reference_cache_max_mb_must_be_positive(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(reference_cache_max_mb=value)


@pytest.mark.unit
def test_reference_sync_interval_below_minimum_names_only_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS", "899")
    settings = Settings(photo_library=str(tmp_path))

    with pytest.raises(
        ConfigurationError, match="FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS must be at least"
    ) as excinfo:
        validate_settings(settings)
    assert "899" not in str(excinfo.value)


@pytest.mark.unit
def test_reference_sync_interval_minimum_is_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS", "900")
    monkeypatch.setenv("FRAMEFLOW_REFERENCE_SYNC_ENABLED", "true")
    settings = Settings(photo_library=str(tmp_path))

    validate_settings(settings)
    assert settings.reference_sync_enabled is True
    assert settings.reference_sync_interval_seconds == 900
