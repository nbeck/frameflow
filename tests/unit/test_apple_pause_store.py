"""The stored Apple pause (RM7a): the apple_pause row, reload at startup, no call while paused.

Synthetic values only; no network.
"""

import base64
import logging
import random
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from frameflow.derivatives import DisplayImageCache
from frameflow.domain import Library, Photo, ReferenceSource, reference_photo_id
from frameflow.providers import ReferenceListing, ReferenceState
from frameflow.security import LinkCipher
from frameflow.services.reference_fetch import ApplePause, FetchFailed, ReferenceFetcher
from frameflow.storage import ApplePauseStore, LibraryRepository, initialize_database, open_existing
from frameflow.workers import ReferenceSyncState, ReferenceSyncWorker

pytestmark = pytest.mark.unit

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
ASSET = "SYNTHASSET/0001+x"


class Clock:
    """Monotonic and wall clocks that move together."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def wall(self) -> datetime:
        return NOW + timedelta(seconds=self.t - 1000.0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeProvider:
    provider = "ck"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        self.calls.append("list")
        raise AssertionError("no listing during a pause")

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        self.calls.append(provider_asset_id)
        return b"jpeg-bytes"


class BrokenStore:
    def load(self) -> tuple[datetime, str] | None:
        raise sqlite3.OperationalError("database is locked")

    def extend(self, until: datetime, reason: str) -> None:
        raise sqlite3.OperationalError("database is locked")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "frameflow.db"
    initialize_database(path).close()
    return path


@pytest.fixture
def store(db_path: Path) -> ApplePauseStore:
    return ApplePauseStore(db_path)


def stored(db_path: Path) -> tuple[str, str] | None:
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute("SELECT paused_until, reason FROM apple_pause").fetchone()
    finally:
        connection.close()
    return None if row is None else (row[0], row[1])


# --- the store ---------------------------------------------------------------------------


def test_load_is_none_without_a_row(store: ApplePauseStore) -> None:
    assert store.load() is None


def test_extend_then_load_round_trips_utc(store: ApplePauseStore) -> None:
    until = NOW + timedelta(seconds=300, microseconds=250)

    store.extend(until, "throttled")

    assert store.load() == (until, "throttled")


def test_extend_stores_one_fixed_width_utc_text(store: ApplePauseStore, db_path: Path) -> None:
    store.extend(NOW, "throttled")

    assert stored(db_path) == ("2026-12-06T12:00:00.000000Z", "throttled")


def test_extend_never_shortens_a_longer_pause(store: ApplePauseStore, db_path: Path) -> None:
    store.extend(NOW + timedelta(seconds=600), "throttled")

    store.extend(NOW + timedelta(seconds=60), "other")
    assert store.load() == (NOW + timedelta(seconds=600), "throttled")

    store.extend(NOW + timedelta(seconds=900), "later")
    assert store.load() == (NOW + timedelta(seconds=900), "later")
    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM apple_pause").fetchone() == (1,)
    finally:
        connection.close()


# --- ApplePause with a store -------------------------------------------------------------


def test_pause_for_writes_the_wall_clock_end(store: ApplePauseStore) -> None:
    clock = Clock()
    pause = ApplePause(clock, clock.wall)
    pause.attach_store(store)

    pause.pause_for(300.0, "throttled")

    assert store.load() == (NOW + timedelta(seconds=300), "throttled")


def test_a_new_pause_on_another_connection_sees_the_stored_pause(
    db_path: Path,
) -> None:
    clock = Clock()
    writer = ApplePause(clock, clock.wall)
    writer.attach_store(ApplePauseStore(db_path))  # e.g. the request threads
    writer.pause_for(600.0)

    clock.advance(100.0)  # a restart 100 s later
    reader = ApplePause(clock, clock.wall)  # e.g. the worker, or the next process
    assert not reader.active()
    reader.attach_store(ApplePauseStore(db_path))

    assert reader.active()
    assert reader.paused_until() == pytest.approx(clock.t + 500.0)


def test_an_expired_row_is_ignored(store: ApplePauseStore) -> None:
    clock = Clock()
    store.extend(NOW - timedelta(seconds=1), "throttled")
    pause = ApplePause(clock, clock.wall)

    pause.attach_store(store)

    assert not pause.active()
    assert pause.paused_until() is None


def test_a_row_ending_now_is_ignored(store: ApplePauseStore) -> None:
    clock = Clock()
    store.extend(NOW, "throttled")
    pause = ApplePause(clock, clock.wall)

    pause.attach_store(store)

    assert not pause.active()


def test_reload_never_shortens_a_longer_in_memory_pause(store: ApplePauseStore) -> None:
    clock = Clock()
    store.extend(NOW + timedelta(seconds=60), "throttled")
    pause = ApplePause(clock, clock.wall)
    pause.pause_for(600.0)

    pause.attach_store(store)

    assert pause.paused_until() == clock.t + 600.0


def test_attach_without_a_row_keeps_the_pause_clear(store: ApplePauseStore) -> None:
    pause = ApplePause(Clock(), Clock().wall)

    pause.attach_store(store)

    assert not pause.active()


def test_a_shorter_pause_does_not_shorten_the_stored_one(store: ApplePauseStore) -> None:
    clock = Clock()
    pause = ApplePause(clock, clock.wall)
    pause.attach_store(store)
    pause.pause_for(600.0)

    pause.pause_for(60.0)

    assert store.load() == (NOW + timedelta(seconds=600), "throttled")
    assert pause.paused_until() == clock.t + 600.0


def test_a_store_that_cannot_load_is_not_fatal(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    pause = ApplePause(Clock(), Clock().wall)

    pause.attach_store(BrokenStore())

    assert not pause.active()
    assert "OperationalError" in caplog.text
    assert "database is locked" not in caplog.text  # type name only


def test_a_store_that_cannot_write_keeps_the_memory_pause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    clock = Clock()
    pause = ApplePause(clock, clock.wall)
    pause.attach_store(BrokenStore())

    until = pause.pause_for(120.0)

    assert until == clock.t + 120.0
    assert pause.active()
    assert "could not be stored" in caplog.text


def test_without_a_store_nothing_is_written(db_path: Path) -> None:
    pause = ApplePause(Clock(), Clock().wall)

    pause.pause_for(60.0)

    assert stored(db_path) is None


# --- no Apple call during a reloaded pause -----------------------------------------------


@pytest.fixture
def reloaded(db_path: Path) -> Iterator[tuple[Clock, ApplePause, sqlite3.Connection]]:
    """A database with a stored pause, a fresh pause that reloaded it, and a library."""

    ApplePauseStore(db_path).extend(NOW + timedelta(seconds=600), "throttled")
    connection = open_existing(db_path)
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    LibraryRepository(connection).add_reference(
        Library(
            id="family",
            name="Family",
            provider="ck",
            link_token_enc=cipher.encrypt("family", SECRET),
        ),
        10,
    )
    clock = Clock()
    pause = ApplePause(clock, clock.wall)
    pause.attach_store(ApplePauseStore(db_path))
    assert pause.active()
    yield clock, pause, connection
    connection.close()


def test_fetches_make_no_call_during_a_reloaded_pause(
    reloaded: tuple[Clock, ApplePause, sqlite3.Connection],
) -> None:
    _, pause, connection = reloaded
    provider = FakeProvider()
    fetcher = ReferenceFetcher(
        LibraryRepository(connection),
        LinkCipher(base64.b64decode(KEY_B64)),
        pause,
        provider_factory=lambda library_id, token: provider,
    )
    photo = Photo(
        id=reference_photo_id("ck", "family", ASSET),
        library_id="family",
        source=ReferenceSource("ck", ASSET),
    )

    assert fetcher.blocked("family")
    with pytest.raises(FetchFailed) as excinfo:
        fetcher.prepare(photo)
    assert (excinfo.value.outcome, excinfo.value.record) == ("paused", False)
    assert provider.calls == []
    fetcher.close()


def test_a_poll_makes_no_call_during_a_reloaded_pause(
    reloaded: tuple[Clock, ApplePause, sqlite3.Connection], tmp_path: Path, db_path: Path
) -> None:
    clock, pause, connection = reloaded
    calls: list[tuple[str, str]] = []

    def factory(library_id: str, token: str) -> FakeProvider:
        calls.append((library_id, token))
        return FakeProvider()

    worker = ReferenceSyncWorker(
        db_path,
        LinkCipher(base64.b64decode(KEY_B64)),
        DisplayImageCache(tmp_path / "generated", 1920),
        3600.0,
        ReferenceSyncState(),
        provider_factory=factory,
        pause=pause,
        rng=random.Random(1),  # noqa: S311 - test seed
        monotonic=clock,
        wall=clock.wall,
    )

    worker.tick(connection)
    clock.advance(400.0)  # past the first poll's delay, still inside the 600 s pause
    delay = worker.tick(connection)

    assert calls == []
    assert delay > 0
