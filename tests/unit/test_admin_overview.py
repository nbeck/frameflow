# SPDX-License-Identifier: Apache-2.0
"""Overview, Libraries and Displays pages and their page data (ADR-0015, AD1b)."""

import html as html_lib
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frameflow.api.admin.pages import (
    DisplayView,
    LibraryView,
    attention_items,
    display_views,
    when,
)
from frameflow.api.app import app
from frameflow.api.dependencies import get_auth_config, get_display_failures, get_settings
from frameflow.derivatives import DisplayFailure
from frameflow.domain import Library
from frameflow.services.reference_fetch import get_apple_pause
from frameflow.storage.displays import DisplayRow

ADMIN_SCRIPT = re.compile(r'<script src="/admin/static/admin\.js\?v=[^"]+" defer></script>')

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
PAGES = (
    "/admin",
    "/admin/libraries",
    "/admin/libraries/default",
    "/admin/libraries/family",
    "/admin/displays",
    "/admin/displays/kitchen",
    "/admin/displays/hallway",
)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def kitchen(monkeypatch: pytest.MonkeyPatch) -> None:
    """An environment display for the default library (its token is a synthetic fake)."""

    monkeypatch.setenv("FRAMEFLOW_DISPLAY_TOKENS", "kitchen=synthetic-kitchen-" + "k" * 32)
    get_settings.cache_clear()
    get_auth_config.cache_clear()


def _get(client: TestClient, page: Any, path: str) -> str:
    response = client.get(path, headers=page.headers())
    assert response.status_code == 200, path
    return response.text


def _text(html: str) -> str:
    """Visible text with tags dropped and whitespace collapsed."""

    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _library(
    library_id: str, status: str = "ok", detail: str | None = None, name: str = ""
) -> LibraryView:
    return LibraryView(
        library_id, name or library_id.title(), "local folder", status, detail, 0, "never", 0
    )


def _display(display_id: str, not_seen: bool, last: str = "never") -> DisplayView:
    return DisplayView(display_id, "default", "Default", "frameflow.env", last, "—", not_seen)


# --- Pages --------------------------------------------------------------------------------


def test_nav_lists_every_section_in_order(
    admin_page: Any, admin_data: Any, client: TestClient
) -> None:
    html = _get(client, admin_page, "/admin")

    nav = html[html.index('<ul class="nav">') : html.index("</ul>")]
    links = re.findall(r'<a href="([^"]*)"', nav)
    assert links == ["/admin", "/admin/libraries", "/admin/displays", "/admin/settings"]
    assert 'href="/admin" class="current" aria-current="page"' in html


@pytest.mark.parametrize(
    ("path", "current"),
    [
        ("/admin/libraries/family", "/admin/libraries"),
        ("/admin/displays/hallway", "/admin/displays"),
    ],
)
def test_detail_pages_mark_their_section(
    admin_page: Any, admin_data: Any, client: TestClient, path: str, current: str
) -> None:
    assert f'href="{current}" class="current"' in _get(client, admin_page, path)


@pytest.mark.usefixtures("default_database")
def test_overview_with_nothing_to_report(admin_page: Any, client: TestClient) -> None:
    text = _text(_get(client, admin_page, "/admin"))

    assert "Nothing needs attention." in text
    assert "Default default local folder ok 0 never 0" in text


def test_overview_lists_what_needs_attention(
    admin_page: Any,
    admin_data: Any,
    kitchen: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_data.libraries.set_status("family", "degraded", "anomaly")
    monkeypatch.setattr(
        get_apple_pause(), "ends_at", lambda: datetime.now(UTC) + timedelta(minutes=30)
    )
    failures = type("Failures", (), {"snapshot": lambda self: [DisplayFailure("x", None, "e")]})
    app.dependency_overrides[get_display_failures] = failures
    try:
        html = _get(client, admin_page, "/admin")
    finally:
        del app.dependency_overrides[get_display_failures]
    text = _text(html)

    assert "Nothing needs attention." not in text
    assert 'href="/admin/libraries/family">Sync held for Family' in html
    assert "Apple requests paused until" in text
    assert 'href="/admin/displays/hallway">Display hallway: never seen' in html
    assert "Display kitchen" not in text  # served an hour ago
    assert "1 photo can't be decoded." in text
    # Displays summary: per library, with the ones not seen in 24 h.
    assert "Default 1 0" in text
    assert "Family 1 1" in text


def test_libraries_page(
    admin_page: Any, admin_data: Any, kitchen: None, client: TestClient
) -> None:
    text = _text(_get(client, admin_page, "/admin/libraries"))

    # Default first, labelled local folder; env displays count for the default library.
    assert text.index("Default default") < text.index("Family family")
    assert "Default default local folder ok 1 never 1" in text
    assert "Family family iCloud shared album ok 0 never 1" in text


def test_reference_library_detail(admin_page: Any, admin_data: Any, client: TestClient) -> None:
    html = _get(client, admin_page, "/admin/libraries/family")
    text = _text(html)

    assert "<title>Family · FrameFlow admin</title>" in html
    assert "Album link set" in text
    assert "Last poll outcome —" in text
    assert "Skipped videos 0" in text
    assert "Display image cache 0.0 MB of 1024 MB (0 files)" in text
    assert 'href="/admin/displays/hallway">hallway</a>' in html


def test_missing_link_shows_missing(admin_page: Any, admin_data: Any, client: TestClient) -> None:
    admin_data.connection.execute("UPDATE libraries SET link_token_enc = NULL WHERE id='family'")
    admin_data.connection.commit()

    assert "Album link missing" in _text(_get(client, admin_page, "/admin/libraries/family"))


def test_local_library_detail_has_no_link_or_cache(
    admin_page: Any, admin_data: Any, kitchen: None, client: TestClient
) -> None:
    html = _get(client, admin_page, "/admin/libraries/default")
    text = _text(html)

    assert "Album link" not in text
    assert "Display image cache" not in text
    assert "Photos available 1" in text
    assert 'href="/admin/displays/kitchen">kitchen</a>' in html
    assert "hallway" not in text


def test_displays_page(admin_page: Any, admin_data: Any, kitchen: None, client: TestClient) -> None:
    text = _text(_get(client, admin_page, "/admin/displays"))

    assert re.search(r"kitchen Default frameflow\.env \S+ \S+ \S+ \S+ \(1 h 0 min ago\) —", text)
    assert re.search(r"hallway Family displays table never not seen in 24 h \d{4}-", text)


def test_display_detail(
    admin_page: Any, admin_data: Any, kitchen: None, client: TestClient
) -> None:
    admin_data.served("kitchen", hours_ago=23)
    admin_data.served("kitchen", hours_ago=30)

    html = _get(client, admin_page, "/admin/displays/kitchen")
    text = _text(html)

    assert "Photos served in the last 24 h 2" in text
    assert "Source frameflow.env" in text
    assert "not seen in 24 h" not in text
    # AD1 never shows a display URL or token, not even masked.
    assert "/displays/kitchen/photo" not in html
    assert "token" not in text.lower()


@pytest.mark.parametrize("path", ["/admin/libraries/nope", "/admin/displays/nope"])
def test_unknown_ids_are_404(
    admin_page: Any, admin_data: Any, client: TestClient, path: str
) -> None:
    assert client.get(path, headers=admin_page.headers()).status_code == 404


def test_new_pages_have_no_inline_script_or_style(
    admin_page: Any, admin_data: Any, kitchen: None, client: TestClient
) -> None:
    for path in PAGES:
        # The one external script (Copy button, AD2b) is allowed; nothing inline.
        lowered = ADMIN_SCRIPT.sub("", _get(client, admin_page, path).lower(), count=1)
        assert "<script" not in lowered, path
        assert "<style" not in lowered, path
        assert " style=" not in lowered, path


def test_library_names_are_escaped(admin_page: Any, admin_data: Any, client: TestClient) -> None:
    admin_data.connection.execute("UPDATE libraries SET name = '<b>x</b>' WHERE id = 'family'")
    admin_data.connection.commit()

    html = _get(client, admin_page, "/admin/libraries")

    assert "<b>x</b>" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html


# --- Page data ----------------------------------------------------------------------------


def test_attention_is_empty_when_all_is_well() -> None:
    assert attention_items((_library("default"),), None, (), 0, NOW) == ()


def test_attention_rules_in_order() -> None:
    libraries = (
        _library("degraded", "degraded", "slow"),
        _library("revoked", "revoked", "link_revoked"),
        _library("held", "degraded", "anomaly"),
        _library("fine"),
    )
    displays = (_display("seen", False, "x"), _display("stale", True, "y"), _display("new", True))

    items = attention_items(libraries, NOW + timedelta(hours=2), displays, 3, NOW)

    assert [(item.text, item.href) for item in items] == [
        ("Sync held for Held: the removal guard stopped it.", "/admin/libraries/held"),
        ("Revoked: link revoked (link_revoked)", "/admin/libraries/revoked"),
        ("Degraded: degraded (slow)", "/admin/libraries/degraded"),
        ("Apple requests paused until 2026-12-16 8:00 PM UTC (in 2 h 0 min)", None),
        ("Display stale: not seen in 24 h", "/admin/displays/stale"),
        ("Display new: never seen", "/admin/displays/new"),
        ("3 photos can't be decoded.", None),
    ]


def test_attention_skips_a_pause_that_has_ended() -> None:
    assert attention_items((), NOW - timedelta(seconds=1), (), 0, NOW) == ()


def test_display_seen_exactly_24_h_ago_is_not_flagged() -> None:
    libraries = [Library(id="default", name="Default", provider="local")]
    table = [DisplayRow("hall", "default", "digest", "2026-12-01 10:00:00")]
    last_seen = {"kitchen": NOW - timedelta(hours=24), "hall": NOW - timedelta(hours=24, seconds=1)}

    views = display_views(table, ["kitchen"], libraries, last_seen, NOW)

    assert [(view.id, view.source, view.not_seen) for view in views] == [
        ("kitchen", "frameflow.env", False),
        ("hall", "displays table", True),
    ]
    assert views[1].created == "2026-12-01 10:00 AM UTC"
    assert "digest" not in repr(views)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (None, "never"),
        (NOW - timedelta(hours=3, minutes=2), "2026-12-16 2:58 PM UTC (3 h 2 min ago)"),
        (NOW + timedelta(minutes=5), "2026-12-16 6:05 PM UTC (in 5 min)"),
        (datetime(2026, 12, 16, 17, 59), "2026-12-16 5:59 PM UTC (1 min ago)"),
    ],
)
def test_when(moment: datetime | None, expected: str) -> None:
    assert when(moment, NOW) == expected
