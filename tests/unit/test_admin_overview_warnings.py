# SPDX-License-Identifier: Apache-2.0
"""The Overview's database and "no photo served" warnings (#197)."""

import html as html_lib
import re
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from frameflow.api.admin import pages
from frameflow.api.admin.pages import (
    CANNOT_SAVE,
    STATUS_UNAVAILABLE,
    attention_items,
    same_time_yesterday,
    stopped_displays,
)
from frameflow.api.app import app
from frameflow.api.dependencies import get_auth_config, get_health_probe, get_settings
from frameflow.services.health_probe import CACHE_SECONDS, FAILING_SECONDS
from frameflow.storage import open_read_only

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)
STOPPED = "Display hallway: no photo served in 1 hour"


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pages, "display_zone", lambda: UTC)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def lock_holder(admin_data: Any) -> Iterator[sqlite3.Connection]:
    """A second connection that a test can leave holding a lock."""

    path = admin_data.connection.execute("PRAGMA database_list").fetchone()[2]
    connection = sqlite3.connect(path, timeout=0, isolation_level=None)
    yield connection
    connection.close()


def _overview(client: TestClient, page: Any) -> str:
    response = client.get("/admin", headers=page.headers())
    assert response.status_code == 200
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", response.text)).split())


# --- Rule A -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ago", "warns"),
    [
        (timedelta(minutes=5), False),
        (HOUR, False),
        (HOUR + SECOND, True),
        (24 * HOUR, True),
        (24 * HOUR + SECOND, False),  # "not seen in 24 h" covers it from here
        (None, False),
    ],
)
def test_time_since_the_last_photo(ago: timedelta | None, warns: bool) -> None:
    last_seen = {} if ago is None else {"hall": NOW - ago}

    assert stopped_displays(["hall"], last_seen, {"hall"}, NOW) == (("hall",) if warns else ())


def test_a_display_not_served_at_this_time_yesterday_is_skipped() -> None:
    last_seen = {"hall": NOW - 3 * HOUR, "den": NOW - 3 * HOUR}

    assert stopped_displays(["hall", "den"], last_seen, {"den"}, NOW) == ("den",)


def test_the_window_follows_the_clock_when_it_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clocks went forward on 2026-03-08, so 9 AM yesterday was 23 hours ago."""

    monkeypatch.setattr(pages, "display_zone", lambda: ZoneInfo("America/Chicago"))
    now = datetime(2026, 3, 8, 14, 0, tzinfo=UTC)

    assert same_time_yesterday(now) == (
        datetime(2026, 3, 7, 14, 30, tzinfo=UTC),
        datetime(2026, 3, 7, 15, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("offset", "inside"),
    [
        (timedelta(minutes=-30), True),
        (timedelta(0), True),
        (timedelta(minutes=-30) - SECOND, False),
        (SECOND, False),
    ],
)
def test_yesterdays_window_includes_its_edges(
    admin_data: Any, offset: timedelta, inside: bool
) -> None:
    admin_data.now = NOW + offset
    admin_data.served("hallway", hours_ago=24)

    served = admin_data.history.served_between(*same_time_yesterday(NOW))

    assert ("hallway" in served) is inside


@pytest.mark.parametrize(
    ("hours_ago", "warns"),
    [
        ((2, 24.2), True),  # on at this time yesterday, silent for 2 h
        ((0.5, 24.2), False),  # served recently
        ((), False),  # idle: never served
        ((24.2,), False),  # idle since yesterday
        ((2, 9, 26), False),  # asleep: off at this time yesterday too
        ((6.2, 23.7, 30.2), False),  # asleep: 18 minutes before its usual wake time
        ((6.8, 23.7, 24.2), True),  # did not come back at its usual wake time
    ],
)
def test_overview_warns_for_a_stopped_display(
    admin_page: Any, admin_data: Any, client: TestClient, hours_ago: tuple[float, ...], warns: bool
) -> None:
    for hours in hours_ago:
        admin_data.served("hallway", hours_ago=hours)

    assert (STOPPED in _overview(client, admin_page)) is warns


def test_overview_never_warns_for_an_environment_display(
    admin_page: Any, admin_data: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAMEFLOW_DISPLAY_TOKENS", "porch=synthetic-porch-" + "p" * 32)
    get_settings.cache_clear()
    get_auth_config.cache_clear()
    for display_id in ("porch", "hallway"):
        admin_data.served(display_id, hours_ago=2)
        admin_data.served(display_id, hours_ago=24)

    text = _overview(client, admin_page)

    assert STOPPED in text
    assert "Display porch" not in text


# --- Database -----------------------------------------------------------------------------


def test_database_items_come_first_and_stopped_displays_link_to_their_page() -> None:
    items = attention_items(
        (), None, (), 1, NOW, can_save=False, readable=False, stopped=("hallway",)
    )

    assert [(item.text, item.href) for item in items] == [
        (CANNOT_SAVE, None),
        (STATUS_UNAVAILABLE, None),
        (STOPPED, "/admin/displays/hallway"),
        ("1 photo can't be decoded.", None),
    ]


def test_overview_loads_and_warns_under_a_held_write_lock(
    admin_page: Any, admin_data: Any, client: TestClient, lock_holder: sqlite3.Connection
) -> None:
    assert CANNOT_SAVE not in _overview(client, admin_page)
    get_health_probe.cache_clear()
    lock_holder.execute("BEGIN IMMEDIATE")

    text = _overview(client, admin_page)

    assert CANNOT_SAVE in text
    assert STATUS_UNAVAILABLE not in text  # in WAL mode a writer does not block reads
    assert "Family family iCloud shared album ok" in text


def test_overview_warns_when_only_the_shared_connection_is_stuck(
    admin_page: Any, admin_data: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(admin_data.connection, "clock", lambda: now)
    monkeypatch.setattr(get_health_probe(), "_clock", lambda: now)
    admin_data.connection.write_failed()
    now += FAILING_SECONDS
    admin_data.connection.write_failed()
    assert CANNOT_SAVE in _overview(client, admin_page)

    admin_data.connection.write_succeeded()
    now += CACHE_SECONDS
    assert CANNOT_SAVE not in _overview(client, admin_page)


def test_overview_loads_when_the_database_cannot_be_read(
    admin_page: Any,
    admin_data: Any,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without WAL, an exclusive lock blocks reads too."""

    path = admin_data.connection.execute("PRAGMA database_list").fetchone()[2]
    mode = admin_data.connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
    assert mode == "delete"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        text = _overview(client, admin_page)
        elapsed = time.monotonic() - started
    finally:
        holder.close()

    assert CANNOT_SAVE in text
    assert STATUS_UNAVAILABLE in text
    assert "Nothing needs attention." not in text
    assert "All displays" not in text  # no empty tables that look like real data
    assert path not in text
    assert elapsed < 4  # two 1 s waits, not the shared connection's 5 s
    assert "admin overview: the database could not be read (SQLITE_BUSY)" in caplog.text


def test_overview_does_not_read_the_shared_connection(
    admin_page: Any, admin_data: Any, client: TestClient
) -> None:
    statements: list[str] = []
    admin_data.connection.set_trace_callback(statements.append)

    _overview(client, admin_page)

    assert statements == []


def test_the_read_only_connection_cannot_write_or_create(admin_data: Any, tmp_path: Path) -> None:
    path = Path(admin_data.connection.execute("PRAGMA database_list").fetchone()[2])
    connection = open_read_only(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM photo_history")
    finally:
        connection.close()

    with pytest.raises(sqlite3.OperationalError):
        open_read_only(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()
