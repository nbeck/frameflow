# SPDX-License-Identifier: Apache-2.0
"""Admin page shell, Settings page, static files, CSRF and time display (ADR-0015, AD1a)."""

import re
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from frameflow import __version__
from frameflow.api.admin import security, timefmt
from frameflow.api.admin.pages import settings_groups
from frameflow.api.admin.routes import STATIC_FILES
from frameflow.api.app import app
from frameflow.api.dependencies import get_settings
from frameflow.config import Settings
from frameflow.storage.schema import SCHEMA_VERSION

ADMIN_SCRIPT = re.compile(r'<script src="/admin/static/admin\.js\?v=[^"]+" defer></script>')

pytestmark = pytest.mark.unit


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _settings_page(client: TestClient, page: Any) -> str:
    response = client.get("/admin/settings", headers=page.headers())
    assert response.status_code == 200
    return response.text


def test_settings_page_shell(admin_page: Any, client: TestClient) -> None:
    html = _settings_page(client, admin_page)

    assert "<title>Settings · FrameFlow admin</title>" in html
    assert f'href="/admin/static/admin.css?v={__version__}"' in html
    assert 'href="/admin/settings" class="current" aria-current="page"' in html
    assert 'href="/cdn-cgi/access/logout"' in html
    assert "operator@example.com" in html
    assert f"FrameFlow {__version__} · schema {SCHEMA_VERSION}" in html
    # TestClient without lifespan: no start time, so no uptime.
    assert " · up " not in html


def test_footer_shows_uptime_from_the_lifespan_start(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.state, "started_monotonic", 0.0, raising=False)
    monkeypatch.setattr("frameflow.api.admin.routes.time.monotonic", lambda: 3 * 3600 + 120.0)

    assert " · up 3 h 2 min · " in _settings_page(client, admin_page)


def test_no_inline_script_or_style(admin_page: Any, client: TestClient) -> None:
    pages = [
        _settings_page(client, admin_page),
        client.get("/admin/settings").text,  # the 403 page
    ]
    for html in pages:
        # The one external script (Copy button, AD2b) is allowed; nothing inline.
        lowered = ADMIN_SCRIPT.sub("", html.lower(), count=1)
        assert "<script" not in lowered
        assert "<style" not in lowered
        assert " style=" not in lowered
        assert "javascript:" not in lowered


def test_templates_autoescape(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAMEFLOW_ENVIRONMENT", "<script>x</script>")
    get_settings.cache_clear()

    html = _settings_page(client, admin_page)

    assert "<script>x</script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html


def test_settings_page_shows_secrets_only_as_set(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = {
        "FRAMEFLOW_ADMIN_TOKEN": "synthetic-admin-" + "a" * 32,
        "FRAMEFLOW_DISPLAY_TOKENS": "kitchen=" + "k" * 40 + ",office=" + "o" * 40,
        "FRAMEFLOW_LINK_KEY": "synthetic-link-key-" + "l" * 32,
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    html = _settings_page(client, admin_page)
    text = re.sub(r"\s+", " ", html)

    for value in secrets.values():
        assert value not in html
    assert "aud-tag-" not in html
    assert "example-team" not in html
    assert "second@example.com" not in html
    assert 'FRAMEFLOW_ADMIN_TOKEN</code></td> <td class="value">set</td>' in text
    assert 'FRAMEFLOW_DISPLAY_TOKENS</code></td> <td class="value">set (2)</td>' in text
    assert 'FRAMEFLOW_LINK_KEY</code></td> <td class="value">set</td>' in text
    assert 'FRAMEFLOW_ACCESS_AUD</code></td> <td class="value">set</td>' in text
    assert 'FRAMEFLOW_ADMIN_EMAILS</code></td> <td class="value">set (2)</td>' in text
    assert "How often the photo changes is set in DAKboard." in html


# Settings fields deliberately left off the Settings page, each with the reason. Empty today:
# every setting is shown. A new field must be added to the page or listed here.
SETTINGS_PAGE_EXCLUSIONS: dict[str, str] = {}

SECRET_VALUE = re.compile(r"(not set|set|set \(\d+\))")


def _is_secret(annotation: Any) -> bool:
    return SecretStr is annotation or SecretStr in getattr(annotation, "__args__", ())


def test_every_setting_appears_once_and_secrets_only_as_set(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = {
        "FRAMEFLOW_ADMIN_TOKEN": "synthetic-admin-" + "a" * 32,
        "FRAMEFLOW_DISPLAY_TOKENS": "kitchen=" + "k" * 40,
        "FRAMEFLOW_LINK_KEY": "synthetic-link-key-" + "l" * 32,
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    settings = get_settings()

    text = re.sub(r"\s+", " ", _settings_page(client, admin_page))

    assert not set(SETTINGS_PAGE_EXCLUSIONS) - set(Settings.model_fields)
    secret_fields = []
    for name, field in Settings.model_fields.items():
        env = f"FRAMEFLOW_{name.upper()}"
        if name in SETTINGS_PAGE_EXCLUSIONS:
            assert f">{env}</code>" not in text
            continue
        assert text.count(f">{env}</code>") == 1, f"{env} must appear exactly once"
        if _is_secret(field.annotation):
            secret_fields.append(name)
            match = re.search(rf">{env}</code></td> <td class=\"value\">([^<]*)</td>", text)
            assert match is not None, env
            assert SECRET_VALUE.fullmatch(match.group(1)), f"{env} shown as {match.group(1)!r}"
            value = getattr(settings, name)
            if value is not None and value.get_secret_value():
                assert value.get_secret_value() not in text
    # Guards the detection itself: today's six secrets are all found.
    assert set(secret_fields) >= {
        "admin_token",
        "display_tokens",
        "link_key",
        "access_team_domain",
        "access_aud",
        "admin_emails",
    }


def _values(settings: Settings) -> dict[str, tuple[str, str]]:
    return {
        row.env: (row.value, row.source)
        for group in settings_groups(settings)
        for row in group.rows
    }


def test_settings_groups_values_and_sources() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        port=9000,
        display_tokens=SecretStr("kitchen=" + "k" * 40),
        admin_emails=SecretStr("a@example.com, A@Example.com, b@example.com"),
    )

    values = _values(settings)

    assert values["FRAMEFLOW_PORT"] == ("9000", "environment")
    assert values["FRAMEFLOW_HOST"][1] == "default"
    assert values["FRAMEFLOW_ADMIN_TOKEN"] == ("not set", "default")
    assert values["FRAMEFLOW_DISPLAY_TOKENS"] == ("set (1)", "environment")
    assert values["FRAMEFLOW_LINK_KEY"] == ("not set", "default")
    # conftest sets the Access settings to "" (present but blank), so only the value counts.
    assert values["FRAMEFLOW_ACCESS_TEAM_DOMAIN"][0] == "not set"
    assert values["FRAMEFLOW_ADMIN_EMAILS"] == ("set (2)", "environment")
    assert [group.title for group in settings_groups(settings)] == [
        "Server",
        "Display",
        "Sync",
        "Reference libraries",
        "Security",
        "Admin page",
    ]


def test_malformed_display_tokens_show_set_without_a_count() -> None:
    settings = Settings(_env_file=None, display_tokens=SecretStr("no-equals-sign"))  # type: ignore[call-arg]

    assert _values(settings)["FRAMEFLOW_DISPLAY_TOKENS"][0] == "set"


def test_blank_secrets_show_not_set() -> None:
    settings = Settings(_env_file=None, admin_token=SecretStr("  "), admin_emails=SecretStr(""))  # type: ignore[call-arg]

    values = _values(settings)
    assert values["FRAMEFLOW_ADMIN_TOKEN"][0] == "not set"
    assert values["FRAMEFLOW_ADMIN_EMAILS"][0] == "not set"


# --- Static files --------------------------------------------------------------------------


def test_every_static_file_ships_in_the_package() -> None:
    package = resources.files("frameflow.api.admin")
    for name in STATIC_FILES:
        assert package.joinpath("static", name).is_file(), name
    for license_text in ("figtree-OFL.txt", "charis-OFL.txt", "nunito-OFL.txt"):
        assert package.joinpath("static", "fonts", license_text).is_file()
    for template in ("base.html", "settings.html", "forbidden.html"):
        assert package.joinpath("templates", template).is_file()


@pytest.mark.parametrize("name", sorted(STATIC_FILES))
def test_static_files_are_served_with_type_and_cache(
    admin_page: Any, client: TestClient, name: str
) -> None:
    response = client.get(f"/admin/static/{name}", headers=admin_page.headers())

    assert response.status_code == 200
    assert response.headers["content-type"] == STATIC_FILES[name]
    assert response.headers["cache-control"] == "private, max-age=604800"
    expected = resources.files("frameflow.api.admin").joinpath("static", name).read_bytes()
    assert response.content == expected


@pytest.mark.parametrize(
    "name",
    [
        "fonts/SOURCES.md",
        "fonts/figtree-OFL.txt",
        "../routes.py",
        "..%2Froutes.py",
        "fonts/../../routes.py",
        "templates/base.html",
        "admin.css/",
        "",
    ],
)
def test_static_allowlist_rejects_everything_else(
    admin_page: Any, client: TestClient, name: str
) -> None:
    response = client.get(f"/admin/static/{name}", headers=admin_page.headers())

    assert response.status_code == 404


def test_static_files_need_the_access_token(admin_page: Any, client: TestClient) -> None:
    assert client.get("/admin/static/admin.css").status_code == 403


def test_css_has_no_remote_urls() -> None:
    css = resources.files("frameflow.api.admin").joinpath("static", "admin.css").read_text()

    assert "http" not in css
    assert "@import" not in css
    for name in STATIC_FILES:
        if name.startswith("fonts/"):
            assert f'url("{name}")' in css


# --- CSRF -----------------------------------------------------------------------------------


def test_csrf_round_trip() -> None:
    token = security.csrf_token("subject-1")

    assert security.verify_csrf("subject-1", token)
    assert token == security.csrf_token("subject-1")
    assert not security.verify_csrf("subject-2", token)
    assert not security.verify_csrf("subject-1", None)
    assert not security.verify_csrf("subject-1", "")
    assert not security.verify_csrf("subject-1", token[:-1] + ("0" if token[-1] != "0" else "1"))


def test_csrf_key_is_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    token = security.csrf_token("subject-1")
    monkeypatch.setattr(security, "_CSRF_KEY", b"\x00" * 32)

    assert not security.verify_csrf("subject-1", token)


# --- Time display -----------------------------------------------------------------------------

WINTER = datetime(2026, 12, 16, 18, 6, tzinfo=UTC)
SUMMER = datetime(2026, 7, 4, 17, 30, tzinfo=UTC)


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> Any:
    def use(value: str | None) -> None:
        if value is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", value)
        timefmt.display_zone.cache_clear()

    yield use
    timefmt.display_zone.cache_clear()


@pytest.mark.parametrize(
    ("tz", "moment", "expected"),
    [
        (None, WINTER, "2026-12-16 6:06 PM UTC"),
        ("", WINTER, "2026-12-16 6:06 PM UTC"),
        ("America/Chicago", WINTER, "2026-12-16 12:06 PM CST"),
        (":America/Chicago", SUMMER, "2026-07-04 12:30 PM CDT"),
        ("UTC", datetime(2026, 1, 2, 0, 5, tzinfo=UTC), "2026-01-02 12:05 AM UTC"),
    ],
)
def test_format_time_uses_tz_with_its_abbreviation(
    zone: Any, tz: str | None, moment: datetime, expected: str
) -> None:
    zone(tz)

    assert timefmt.format_time(moment) == expected


def test_naive_times_are_taken_as_utc(zone: Any) -> None:
    zone("America/Chicago")

    assert timefmt.format_time(datetime(2026, 12, 16, 18, 6)) == "2026-12-16 12:06 PM CST"


def test_invalid_tz_falls_back_to_utc_with_a_warning(
    zone: Any, caplog: pytest.LogCaptureFixture
) -> None:
    zone("Not/AZone")

    assert timefmt.format_time(WINTER) == "2026-12-16 6:06 PM UTC"
    assert "TZ is not an IANA zone name; showing times in UTC" in caplog.text
    assert "Not/AZone" not in caplog.text


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-5, "0 s"),
        (45, "45 s"),
        (60, "1 min"),
        (3 * 3600 + 120, "3 h 2 min"),
        (2 * 86400 + 4 * 3600 + 59, "2 d 4 h"),
    ],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert timefmt.format_duration(seconds) == expected
