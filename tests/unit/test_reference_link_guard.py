"""Link-guarded status writes (RM5b Q1, RM7a): a poll cannot overwrite a replaced link's status.

Synthetic values only; no network.
"""

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from frameflow.derivatives import DisplayImageCache
from frameflow.domain import Library
from frameflow.providers import (
    LinkRevoked,
    ReferenceAsset,
    ReferenceListing,
    ReferenceState,
    RenditionRef,
    Throttled,
)
from frameflow.services import ReferenceSynchronizer, ReferenceSyncOutcome
from frameflow.storage import LibraryRepository, PhotoRepository, initialize_database, open_existing

pytestmark = pytest.mark.unit

OLD_LINK = "AQ==old-ciphertext"
NEW_LINK = "AQ==new-ciphertext"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


class FakeProvider:
    provider = "ck"

    def __init__(self, *results: ReferenceListing | Exception) -> None:
        self.results = list(results)

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:  # pragma: no cover - unused
        raise AssertionError("a sync never fetches renditions")


def asset(asset_id: str) -> ReferenceAsset:
    return ReferenceAsset(
        provider_asset_id=asset_id,
        original_type="public.heic",
        width=4032,
        height=3024,
        rendition=RenditionRef("resJPEGLarge", "sum-1", 123456, 2048, 1536),
        change_tag="tag-1",
        taken_at=NOW,
        added_at=NOW,
        orientation=1,
    )


def listing(*assets: ReferenceAsset, removed: tuple[str, ...] = ()) -> ReferenceListing:
    return ReferenceListing(
        assets=assets,
        removed=frozenset(removed),
        complete=False,
        state=ReferenceState(zone_name="zone", sync_token="sync-2"),  # noqa: S106 - synthetic
        skipped_videos=0,
        skipped_live_video_parts=0,
        fingerprint_mismatches=0,
    )


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    path = tmp_path / "frameflow.db"
    initialize_database(path).close()
    conn = open_existing(path)
    LibraryRepository(conn).add_reference(
        Library(id="smiths", name="smiths", provider="ck", link_token_enc=OLD_LINK), 10
    )
    yield conn
    conn.close()


@pytest.fixture
def synchronizer(connection: sqlite3.Connection, tmp_path: Path) -> ReferenceSynchronizer:
    return ReferenceSynchronizer(
        connection, DisplayImageCache(tmp_path / "generated", 1920), lambda: NOW
    )


def library(connection: sqlite3.Connection) -> Library:
    found = LibraryRepository(connection).get("smiths")
    assert found is not None
    return found


# --- the repository guard ----------------------------------------------------------------


def test_guarded_write_applies_when_the_link_matches(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)

    wrote = repository.set_status("smiths", "degraded", "x", expected_link_token_enc=OLD_LINK)

    assert wrote is True
    assert (library(connection).status, library(connection).status_detail) == ("degraded", "x")


def test_guarded_write_is_skipped_when_the_link_changed(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    before = library(connection)
    repository.set_link("smiths", NEW_LINK)
    after_set_link = library(connection)

    wrote = repository.set_status("smiths", "revoked", "x", expected_link_token_enc=OLD_LINK)

    assert wrote is False
    assert library(connection) == after_set_link
    assert after_set_link.link_token_enc != before.link_token_enc


def test_guarded_write_on_a_missing_library_returns_false(connection: sqlite3.Connection) -> None:
    assert (
        LibraryRepository(connection).set_status(
            "nobody", "degraded", "x", expected_link_token_enc=OLD_LINK
        )
        is False
    )


def test_a_null_link_matches_a_null_link(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE libraries SET link_token_enc = NULL WHERE id = 'smiths'")
    connection.commit()
    repository = LibraryRepository(connection)

    assert repository.set_status("smiths", "degraded", "x", expected_link_token_enc=None) is True
    assert repository.set_status("smiths", "ok", None, expected_link_token_enc=OLD_LINK) is False


def test_unguarded_write_is_unchanged(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.set_link("smiths", NEW_LINK)

    assert repository.set_status("smiths", "degraded", "x") is True
    assert repository.set_status("nobody", "degraded", "x") is False


def test_guarded_throttle_keeps_its_deadline(connection: sqlite3.Connection) -> None:
    until = NOW + timedelta(seconds=300)

    LibraryRepository(connection).set_status(
        "smiths", "throttled", None, until, expected_link_token_enc=OLD_LINK
    )

    assert library(connection).throttled_until == until


# --- the synchronizer --------------------------------------------------------------------


def test_revoked_poll_under_the_current_link_degrades(
    connection: sqlite3.Connection, synchronizer: ReferenceSynchronizer
) -> None:
    result = synchronizer.sync(library(connection), FakeProvider(LinkRevoked("gone", status=404)))

    assert result.outcome is ReferenceSyncOutcome.LINK_REVOKED
    assert library(connection).status_detail == "link_revoked"


def test_revoked_poll_after_set_link_writes_nothing(
    connection: sqlite3.Connection, synchronizer: ReferenceSynchronizer
) -> None:
    stale = library(connection)
    LibraryRepository(connection).set_link("smiths", NEW_LINK)
    fresh = library(connection)

    result = synchronizer.sync(stale, FakeProvider(LinkRevoked("gone", status=404)))

    assert result.outcome is ReferenceSyncOutcome.LINK_CHANGED
    assert library(connection) == fresh  # the new link is not marked revoked


def test_revoked_poll_after_removal_is_library_gone(
    connection: sqlite3.Connection, synchronizer: ReferenceSynchronizer
) -> None:
    stale = library(connection)
    LibraryRepository(connection).remove_with_data("smiths")

    result = synchronizer.sync(stale, FakeProvider(LinkRevoked("gone", status=404)))

    assert result.outcome is ReferenceSyncOutcome.LIBRARY_GONE


def test_throttled_poll_after_set_link_keeps_status_but_still_reports_the_pause(
    connection: sqlite3.Connection, synchronizer: ReferenceSynchronizer
) -> None:
    stale = library(connection)
    LibraryRepository(connection).set_link("smiths", NEW_LINK)
    fresh = library(connection)

    result = synchronizer.sync(
        stale, FakeProvider(Throttled("slow down", retry_after=300, status=429))
    )

    assert result.outcome is ReferenceSyncOutcome.THROTTLED
    assert result.throttled_until == NOW + timedelta(seconds=300)  # the worker still pauses
    assert library(connection) == fresh


def test_anomaly_hold_after_set_link_writes_nothing(
    connection: sqlite3.Connection, synchronizer: ReferenceSynchronizer
) -> None:
    ids = tuple(f"a{i}" for i in range(1, 7))
    first = synchronizer.sync(library(connection), FakeProvider(listing(*(asset(i) for i in ids))))
    assert first.outcome is ReferenceSyncOutcome.APPLIED
    stale = library(connection)
    LibraryRepository(connection).set_link("smiths", NEW_LINK)
    fresh = library(connection)

    held = synchronizer.sync(stale, FakeProvider(listing(removed=ids[:4])))

    assert held.outcome is ReferenceSyncOutcome.LINK_CHANGED
    assert library(connection) == fresh
    assert len(PhotoRepository(connection).reference_rows("smiths")) == 6  # nothing removed
