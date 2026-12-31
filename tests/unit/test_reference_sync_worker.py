"""Reference sync worker (RM5c): decision, schedule, outcomes, isolation, logging, lifecycle.

Every provider here is a fake: no network, synthetic tokens and asset IDs only.
"""

import base64
import logging
import random
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

import frameflow.workers.reference_sync as module
from frameflow.config import Settings
from frameflow.derivatives import DisplayImageCache
from frameflow.domain import Library
from frameflow.providers import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceAsset,
    ReferenceListing,
    ReferenceState,
    RenditionRef,
    Throttled,
)
from frameflow.security import LinkCipher
from frameflow.services import ReferenceSynchronizer, ReferenceSyncOutcome, ReferenceSyncResult
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import (
    BUSY_TIMEOUT_SECONDS,
    LibraryRepository,
    PhotoRepository,
    initialize_database,
    open_existing,
)
from frameflow.workers import (
    ReferenceSyncState,
    ReferenceSyncWorker,
    reference_worker_decision,
)

pytestmark = pytest.mark.unit

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
OTHER_SECRET = "SYNTHLINKTOKENOTHER98765"  # noqa: S105 - synthetic
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
INTERVAL = 3600.0
SEED = 1234


class Clock:
    """Fake monotonic and wall clocks that move together."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def wall(self) -> datetime:
        return NOW + timedelta(seconds=self.t - 1000.0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


@dataclass
class FakeProvider:
    results: list[ReferenceListing | Exception]
    full_relists: list[bool] = field(default_factory=list)
    provider: str = "ck"

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        result = self.results.pop(0) if self.results else listing()
        if isinstance(result, Exception):
            raise result
        return result

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:  # pragma: no cover - unused
        raise AssertionError("the worker never fetches renditions")


@dataclass
class Factory:
    """Provider factory: records each (library, token) call and hands out queued results."""

    queues: dict[str, list[ReferenceListing | Exception]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    raise_on: dict[str, Exception] = field(default_factory=dict)

    def __call__(self, library: Library, token: str) -> FakeProvider:
        library_id = library.id
        self.calls.append((library_id, token))
        if library_id in self.raise_on:
            raise self.raise_on[library_id]
        return FakeProvider(self.queues.setdefault(library_id, []))

    def polled(self) -> list[str]:
        return [library_id for library_id, _ in self.calls]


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


def listing(*assets: ReferenceAsset, complete: bool = False, videos: int = 0) -> ReferenceListing:
    return ReferenceListing(
        assets=assets,
        removed=frozenset(),
        complete=complete,
        state=ReferenceState(zone_name="zone", sync_token="sync-next"),  # noqa: S106 - synthetic
        skipped_videos=videos,
        skipped_live_video_parts=0,
        fingerprint_mismatches=0,
    )


@dataclass
class World:
    db_path: Path
    connection: sqlite3.Connection
    cipher: LinkCipher
    cache: DisplayImageCache
    clock: Clock
    factory: Factory
    state: ReferenceSyncState

    def worker(self, **kwargs: object) -> ReferenceSyncWorker:
        options: dict[str, object] = {
            "provider_factory": self.factory,
            "rng": random.Random(SEED),  # noqa: S311 - test seed
            "monotonic": self.clock.monotonic,
            "wall": self.clock.wall,
        }
        options.update(kwargs)
        return ReferenceSyncWorker(
            self.db_path,
            self.cipher,
            self.cache,
            INTERVAL,
            self.state,
            **options,  # type: ignore[arg-type]
        )

    def add(self, slug: str, token: str | None = SECRET) -> None:
        blob = self.cipher.encrypt(slug, token) if token else None
        LibraryRepository(self.connection).add_reference(
            Library(id=slug, name=slug, provider="ck", link_token_enc=blob), 10
        )

    def library(self, slug: str) -> Library:
        library = LibraryRepository(self.connection).get(slug)
        assert library is not None
        return library

    def run_until_polled(self, worker: ReferenceSyncWorker, count: int) -> None:
        """Tick, jumping the clock to each returned delay, until `count` polls ran."""

        for _ in range(50):
            delay = worker.tick(self.connection)
            if len(self.factory.calls) >= count:
                return
            self.clock.advance(delay)
        raise AssertionError(f"only {len(self.factory.calls)} polls ran")


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    db_path = tmp_path / "frameflow.db"
    initialize_database(db_path).close()
    connection = open_existing(db_path)
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    yield World(
        db_path,
        connection,
        cipher,
        DisplayImageCache(tmp_path / "generated", 1920),
        Clock(),
        Factory(),
        ReferenceSyncState(),
    )
    connection.close()


def schedules(worker: ReferenceSyncWorker) -> dict[str, module._Schedule]:
    return worker._schedules


# --- Start decision (plan section 10) ---------------------------------------------------


@pytest.mark.parametrize(
    ("enabled", "key", "count", "expected"),
    [
        (False, KEY_B64, 1, (False, "FRAMEFLOW_REFERENCE_SYNC_ENABLED is false")),
        (True, None, 1, (False, "FRAMEFLOW_LINK_KEY is not set")),
        (True, KEY_B64, 0, (False, "no reference libraries")),
        (True, KEY_B64, 2, (True, "enabled")),
    ],
)
def test_worker_decision(
    enabled: bool, key: str | None, count: int, expected: tuple[bool, str]
) -> None:
    settings = Settings(
        photo_library="/fake/photos",
        reference_sync_enabled=enabled,
        link_key=None if key is None else SecretStr(key),
    )

    decision = reference_worker_decision(settings, count)

    assert decision == expected
    assert KEY_B64 not in decision[1]


# --- Schedule (plan section 11) ---------------------------------------------------------


def test_first_polls_wait_a_minute_and_are_staggered(world: World) -> None:
    for slug in ("a", "b", "c"):
        world.add(slug)
    worker = world.worker()

    delay = worker.tick(world.connection)

    start = world.clock.t
    due = sorted(s.next_due - start for s in schedules(worker).values())
    assert world.factory.calls == []
    assert all(60.0 <= d <= 60.0 + 600.0 for d in due)
    # one library per third of the ten-minute window: never two at once
    for index, offset in enumerate(due):
        assert 60.0 + index * 200.0 <= offset <= 60.0 + (index + 1) * 200.0
    assert delay == pytest.approx(60.0)  # the next library refresh comes first


def test_stagger_window_is_the_interval_when_shorter(world: World) -> None:
    world.add("a")
    worker = world.worker(refresh_seconds=10_000.0)
    worker._interval = 300.0  # below the ten-minute window

    worker.tick(world.connection)

    offset = schedules(worker)["a"].next_due - world.clock.t
    assert 60.0 <= offset <= 360.0


def test_next_poll_is_interval_with_twenty_percent_jitter(world: World) -> None:
    world.add("a")
    worker = world.worker(refresh_seconds=100_000.0)
    gaps = []
    for _ in range(40):
        world.run_until_polled(worker, len(world.factory.calls) + 1)
        gaps.append(schedules(worker)["a"].next_due - world.clock.t)

    assert all(0.8 * INTERVAL <= gap <= 1.2 * INTERVAL for gap in gaps)
    assert max(gaps) - min(gaps) > 0.1 * INTERVAL  # jitter is actually applied


def test_same_seed_gives_the_same_schedule(world: World) -> None:
    for slug in ("a", "b"):
        world.add(slug)
    first = world.worker()
    second = world.worker()

    first.tick(world.connection)
    second.tick(world.connection)

    assert {k: v.next_due for k, v in schedules(first).items()} == {
        k: v.next_due for k, v in schedules(second).items()
    }


def test_first_poll_is_a_full_relist_then_once_a_day(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a")
    fulls: list[bool] = []
    real_sync = ReferenceSynchronizer.sync

    def spy(self: object, library: Library, provider: object, **kwargs: object) -> object:
        fulls.append(bool(kwargs["full_relist"]))
        return real_sync(self, library, provider, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ReferenceSynchronizer, "sync", spy)
    worker = world.worker(refresh_seconds=100_000.0)

    polls = 0
    while world.clock.t < 1000.0 + 26 * 3600:
        polls += 1
        world.run_until_polled(worker, polls)

    assert fulls[0] is True
    assert fulls.count(True) == 2  # startup, then about 24 hours later
    second = fulls.index(True, 1)
    assert 20 <= second <= 30  # hourly polls: the re-list comes back after a day
    assert all(not full for full in fulls[1:second])


def test_full_relist_is_retried_when_it_does_not_apply(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [ProviderUnavailable("down")]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)
    assert schedules(worker)["a"].last_full is None
    world.run_until_polled(worker, 2)

    assert schedules(worker)["a"].last_full is not None


# --- Outcomes (plan section 12) ---------------------------------------------------------


def test_applied_poll_updates_library_and_state(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [listing(asset("asset-1"), complete=True, videos=2)]
    worker = world.worker()

    world.run_until_polled(worker, 1)

    library = world.library("a")
    assert library.status == "ok"
    assert library.last_synced_at is not None
    report = world.state.snapshot()["a"]
    assert report.outcome == "applied"
    assert report.skipped_videos == 2
    assert world.factory.calls == [("a", SECRET)]


def test_one_library_failing_does_not_stop_the_next(world: World) -> None:
    world.add("a")
    world.add("b")
    world.factory.raise_on["a"] = RuntimeError("boom")
    world.factory.queues["b"] = [listing(asset("asset-1"), complete=True)]
    worker = world.worker()

    world.run_until_polled(worker, 2)

    snapshot = world.state.snapshot()
    assert snapshot["a"].outcome == "error"
    assert snapshot["b"].outcome == "applied"
    assert world.library("b").status == "ok"
    # the failed library is still scheduled for its next poll
    assert schedules(worker)["a"].next_due > world.clock.t


def test_provider_failure_is_recorded_and_retried(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [ProviderUnavailable("down"), listing(complete=True)]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)
    assert world.state.snapshot()["a"].outcome == "failed"
    world.run_until_polled(worker, 2)

    assert world.state.snapshot()["a"].outcome == "applied"


def test_throttled_pauses_every_library(world: World) -> None:
    world.add("a")
    world.add("b")
    world.factory.queues["a"] = [Throttled("slow down", retry_after=5.0)]
    worker = world.worker(refresh_seconds=100_000.0)
    # make both due at the same moment
    worker.tick(world.connection)
    for schedule in schedules(worker).values():
        schedule.next_due = world.clock.t + 60.0
    world.clock.advance(60.0)

    delay = worker.tick(world.connection)

    assert world.factory.polled() == ["a"]  # b was due too but is paused
    assert world.state.snapshot()["a"].outcome == "throttled"
    assert delay >= 60.0  # at least a minute even though the provider said 5 s
    world.clock.advance(30.0)
    worker.tick(world.connection)
    assert world.factory.polled() == ["a"]  # still paused
    world.clock.advance(31.0)
    worker.tick(world.connection)
    assert world.factory.polled() == ["a", "b"]


def test_throttled_pause_follows_a_longer_retry_after(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [Throttled("slow down", retry_after=600.0)]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)

    paused_until = worker._pause.paused_until()
    assert paused_until is not None
    assert paused_until - world.clock.t == pytest.approx(600.0, abs=1.0)


def test_revoked_link_degrades_and_keeps_polling(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [LinkRevoked("gone")]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)

    library = world.library("a")
    assert (library.status, library.status_detail) == ("degraded", "link_revoked")
    assert world.state.snapshot()["a"].outcome == "link_revoked"
    assert "a" in schedules(worker)


def test_undecryptable_link_degrades_without_calling_the_provider(world: World) -> None:
    world.add("a")
    world.connection.execute(
        "UPDATE libraries SET link_token_enc = ? WHERE id = 'a'",
        (LinkCipher(b"OTHERKEY" * 4).encrypt("a", OTHER_SECRET),),
    )
    world.connection.commit()
    worker = world.worker(refresh_seconds=100_000.0)

    worker.tick(world.connection)
    world.clock.advance(60.0 + 600.0)
    worker.tick(world.connection)

    library = world.library("a")
    assert (library.status, library.status_detail) == ("degraded", "link_key")
    assert world.state.snapshot()["a"].outcome == "link_key"
    assert world.factory.calls == []


def test_missing_link_degrades_without_calling_the_provider(world: World) -> None:
    world.add("a", token=None)
    worker = world.worker(refresh_seconds=100_000.0)

    worker.tick(world.connection)
    world.clock.advance(60.0 + 600.0)
    worker.tick(world.connection)

    assert world.library("a").status_detail == "link_key"
    assert world.factory.calls == []


def test_skipped_counts_kept_when_a_poll_has_no_listing(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [
        listing(asset("asset-1"), complete=True, videos=3),
        ProviderUnavailable("down"),
    ]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 2)

    report = world.state.snapshot()["a"]
    assert report.outcome == "failed"
    assert report.skipped_videos == 3


def test_state_record_without_previous_counts_is_zero() -> None:
    state = ReferenceSyncState()

    state.record("a", "failed", NOW, ReferenceSyncResult(ReferenceSyncOutcome.FAILED))

    assert state.snapshot()["a"].skipped_videos == 0


# --- Library list changes ---------------------------------------------------------------


def test_refresh_adds_new_and_drops_removed_libraries(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [listing(complete=True)]
    worker = world.worker(refresh_seconds=60.0)
    world.run_until_polled(worker, 1)
    assert "a" in world.state.snapshot()

    world.connection.execute("DELETE FROM libraries WHERE id = 'a'")
    world.connection.commit()
    world.add("b")
    world.clock.advance(60.0)
    worker.tick(world.connection)

    assert set(schedules(worker)) == {"b"}
    assert "a" not in world.state.snapshot()
    due = schedules(worker)["b"].next_due - world.clock.t
    assert due >= 60.0  # a new library also waits a minute


def test_library_removed_before_its_poll_is_dropped(world: World) -> None:
    world.add("a")
    worker = world.worker(refresh_seconds=100_000.0)
    worker.tick(world.connection)
    world.connection.execute("DELETE FROM libraries WHERE id = 'a'")
    world.connection.commit()

    world.clock.advance(60.0 + 600.0)
    worker.tick(world.connection)

    assert schedules(worker) == {}
    assert world.factory.calls == []


def test_library_gone_mid_poll_is_dropped(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("a")
    monkeypatch.setattr(
        ReferenceSynchronizer,
        "sync",
        lambda *a, **k: ReferenceSyncResult(ReferenceSyncOutcome.LIBRARY_GONE),
    )
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)

    assert schedules(worker) == {}
    assert "a" not in world.state.snapshot()


def test_delay_never_below_a_second(world: World) -> None:
    worker = world.worker(refresh_seconds=0.0)

    assert worker.tick(world.connection) == 1.0


# --- Secrets never logged (plan section 13) ---------------------------------------------


def test_no_token_or_url_in_logs(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    world.add("a")
    world.add("b")
    world.add("c")
    leak = f"bad https://p01-sharedstreams.example.test/{SECRET}/x?sig=abc token {SECRET}"
    world.factory.raise_on["a"] = RuntimeError(leak)
    world.factory.queues["b"] = [ProviderUnavailable(leak)]
    world.factory.queues["c"] = [listing(asset("asset-raw-id-1"), complete=True)]
    worker = world.worker()

    world.run_until_polled(worker, 3)

    assert "Reference sync a failed: RuntimeError" in caplog.text
    assert SECRET not in caplog.text
    assert "https://" not in caplog.text
    assert "asset-raw-id-1" not in caplog.text
    assert KEY_B64 not in caplog.text


def test_token_is_passed_as_a_secret_to_the_synchronizer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a")
    seen: list[tuple[str, ...]] = []

    def spy(self: object, library: Library, provider: object, **kwargs: object) -> object:
        seen.append(tuple(kwargs["secrets"]))  # type: ignore[arg-type]
        return ReferenceSyncResult(ReferenceSyncOutcome.FAILED)

    monkeypatch.setattr(ReferenceSynchronizer, "sync", spy)
    worker = world.worker()

    world.run_until_polled(worker, 1)

    assert seen == [(SECRET,)]
    # the worker keeps no copy (the fake factory's own call log is the test's, not the worker's)
    kept = {k: v for k, v in vars(worker).items() if k != "_provider_factory"}
    assert not any(SECRET in repr(value) for value in kept.values())


# --- Own connection and locking (plan section 5) ----------------------------------------


def test_worker_uses_its_own_connection(world: World) -> None:
    world.add("a")
    world.factory.queues["a"] = [listing(complete=True)]
    worker = world.worker(monotonic=time.monotonic, wall=lambda: datetime.now(UTC))
    worker._schedules = {}
    polled = threading.Event()
    connections: list[sqlite3.Connection] = []
    real_tick = worker.tick

    def tick(connection: sqlite3.Connection) -> float:
        connections.append(connection)
        polled.set()
        return real_tick(connection)

    worker.tick = tick  # type: ignore[method-assign]
    worker.start()
    try:
        assert polled.wait(5.0)
    finally:
        worker.stop()

    assert worker.connection_id is not None
    assert worker.connection_id != id(world.connection)
    assert all(c is not world.connection for c in connections)
    assert connections[0] is not None
    with pytest.raises(sqlite3.ProgrammingError):  # closed on stop
        connections[0].execute("SELECT 1")


def test_worker_connection_has_the_server_busy_timeout(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeouts: list[float] = []
    real_open = open_existing

    def spy(path: Path, timeout: float = 10.0) -> sqlite3.Connection:
        timeouts.append(timeout)
        return real_open(path, timeout=timeout)

    monkeypatch.setattr(module, "open_existing", spy)
    worker = world.worker(refresh_seconds=100_000.0)
    worker.start()
    worker.stop()

    assert timeouts == [BUSY_TIMEOUT_SECONDS]


def test_locked_database_fails_the_poll_and_retries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a")
    world.factory.queues["a"] = [listing(asset("asset-1"), complete=True)] * 2
    worker_connection = open_existing(world.db_path, timeout=0.05)
    blocker = open_existing(world.db_path)
    worker = world.worker(refresh_seconds=100_000.0)
    worker.tick(worker_connection)
    world.clock.advance(60.0 + 600.0)

    blocker.execute("BEGIN IMMEDIATE")
    try:
        worker.tick(worker_connection)
    finally:
        blocker.rollback()
        blocker.close()

    assert world.state.snapshot()["a"].outcome == "failed"
    assert world.library("a").status == "ok"  # the default; nothing was written
    world.run_until_polled(worker, 2)
    assert world.state.snapshot()["a"].outcome == "applied"
    worker_connection.close()


def test_unopenable_database_logs_and_exits(
    tmp_path: Path, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    worker = ReferenceSyncWorker(
        tmp_path / "missing.db", world.cipher, world.cache, INTERVAL, world.state
    )
    worker.start()
    worker.stop()

    assert "could not open the database: DatabaseUnavailableError" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_a_failing_step_is_logged_and_the_loop_continues(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    worker = world.worker(refresh_seconds=0.01)
    calls = threading.Event()
    count = 0

    def tick(connection: sqlite3.Connection) -> float:
        nonlocal count
        count += 1
        if count >= 2:
            calls.set()
        raise RuntimeError(f"step failed https://example.test/{SECRET}")

    worker.tick = tick  # type: ignore[method-assign]
    worker.start()
    try:
        assert calls.wait(5.0)
    finally:
        worker.stop()

    assert "Reference sync worker step failed: RuntimeError" in caplog.text
    assert "https://" not in caplog.text


# --- Lifecycle (plan section 14) --------------------------------------------------------


def test_start_and_stop_join_the_thread(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    worker = world.worker()

    worker.start()
    thread = worker._thread
    worker.start()  # a second start is a no-op
    assert worker._thread is thread
    assert thread is not None and thread.is_alive()
    assert thread.name == "frameflow-reference-sync"
    assert thread.daemon

    worker.stop()

    assert not thread.is_alive()
    assert worker.stopping
    assert "Reference sync worker stopped" in caplog.text


def test_stop_without_start_is_safe(world: World) -> None:
    world.worker().stop()


def test_stop_warns_when_the_thread_does_not_finish(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    worker = world.worker()
    release = threading.Event()
    entered = threading.Event()

    def tick(connection: sqlite3.Connection) -> float:
        entered.set()
        release.wait(5.0)
        return 1.0

    worker.tick = tick  # type: ignore[method-assign]
    worker.start()
    assert entered.wait(5.0)
    worker.stop(timeout=0.05)
    release.set()

    assert "did not stop within" in caplog.text


def test_stop_ends_a_round_of_due_polls(world: World) -> None:
    world.add("a")
    world.add("b")
    worker = world.worker(refresh_seconds=100_000.0)
    worker.tick(world.connection)
    for schedule in schedules(worker).values():
        schedule.next_due = world.clock.t
    real_factory = world.factory

    def stopping_factory(library: Library, token: str) -> FakeProvider:
        worker._stop_event.set()
        return real_factory(library, token)

    worker._provider_factory = stopping_factory
    worker.tick(world.connection)

    assert world.factory.polled() == ["a"]


# --- Apple request budgets and the link guard (RM7a) -------------------------------------


def _budget(world: World, per_library: int = 3, global_limit: int = 100) -> RequestBudget:
    return RequestBudget(per_library, global_limit, monotonic=world.clock.monotonic)


def test_spent_library_budget_skips_the_poll_and_reschedules(world: World) -> None:
    world.add("a")
    world.add("b")
    budget = _budget(world)
    for _ in range(3):
        budget.record("a")
    worker = world.worker(budget=budget)
    worker.tick(world.connection)
    world.clock.advance(700.0)  # past both first polls

    worker.tick(world.connection)

    assert world.factory.polled() == ["b"]  # only the library with budget left
    wait = budget.wait_seconds("a")
    assert wait > 0
    assert schedules(worker)["a"].next_due == pytest.approx(world.clock.t + wait)


def test_spent_global_budget_skips_every_poll(world: World) -> None:
    world.add("a")
    world.add("b")
    budget = _budget(world, per_library=50, global_limit=2)
    budget.record("other")
    budget.record("other")
    worker = world.worker(budget=budget)
    worker.tick(world.connection)
    world.clock.advance(700.0)

    delay = worker.tick(world.connection)

    assert world.factory.calls == []
    assert delay > 1.0  # pushed out, not a tight retry loop


def test_a_budget_hold_logs_scope_without_secrets(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    world.add("a")
    budget = _budget(world, per_library=1)
    budget.record("a")
    worker = world.worker(budget=budget)
    worker.tick(world.connection)
    world.clock.advance(700.0)

    worker.tick(world.connection)

    assert "library Apple request budget spent" in caplog.text
    assert SECRET not in caplog.text


def test_the_poll_runs_once_the_budget_frees(world: World) -> None:
    world.add("a")
    budget = _budget(world, per_library=1)
    budget.record("a")
    worker = world.worker(budget=budget)
    worker.tick(world.connection)
    world.clock.advance(700.0)
    worker.tick(world.connection)
    assert world.factory.calls == []

    world.clock.advance(3600.0)
    worker.tick(world.connection)

    assert world.factory.polled() == ["a"]


def test_undecryptable_link_does_not_degrade_a_replaced_link(world: World) -> None:
    world.add("a", token=None)  # a stored row without a usable link
    stale = world.library("a")
    LibraryRepository(world.connection).set_link("a", world.cipher.encrypt("a", SECRET))
    fresh = world.library("a")

    token = world.worker()._decrypt(LibraryRepository(world.connection), stale)

    assert token is None
    assert world.library("a") == fresh  # the new link's status is untouched


# --- Revoke confirmation, purge and sweep (RM7b) ----------------------------------------


def seed_photos(world: World, slug: str, count: int = 2) -> list[str]:
    """Insert `count` synthetic reference photos with one history row each; return IDs."""

    ids = [f"ck-{slug}-{index:04d}" for index in range(count)]
    for index, photo_id in enumerate(ids):
        world.connection.execute(
            "INSERT INTO photos (library_id, source_path, file_size, width, height,"
            " image_format, modified_at, photo_key, available, provider_asset_id)"
            " VALUES (?, NULL, 0, 0, 0, '', '', ?, 1, ?)",
            (slug, photo_id, f"asset-{slug}-{index}"),
        )
        world.connection.execute(
            "INSERT INTO photo_history (photo_id, client_name) VALUES (?, 'display-1')",
            (photo_id,),
        )
    world.connection.commit()
    return ids


def seed_cache_dir(world: World, slug: str) -> Path:
    directory = world.cache._directory / slug / "ab"
    directory.mkdir(parents=True)
    (directory / f"ck-{slug}.jpg").write_bytes(b"synthetic")
    return directory.parent


def counts(world: World, slug: str) -> tuple[int, int]:
    photos = world.connection.execute(
        "SELECT COUNT(*) FROM photos WHERE library_id = ?", (slug,)
    ).fetchone()[0]
    history = world.connection.execute(
        "SELECT COUNT(*) FROM photo_history WHERE photo_id IN"
        " (SELECT photo_key FROM photos WHERE library_id = ?)",
        (slug,),
    ).fetchone()[0]
    return photos, history


def poll_revoked_twice(world: World, worker: ReferenceSyncWorker, slug: str = "a") -> None:
    world.factory.queues[slug] = [LinkRevoked("gone"), LinkRevoked("gone")]
    world.run_until_polled(worker, 1)
    assert world.library(slug).status == "degraded"  # first LinkRevoked: not purged yet
    world.run_until_polled(worker, 2)


def test_first_revoke_schedules_a_confirming_poll_without_purging(world: World) -> None:
    world.add("a")
    seed_photos(world, "a")
    world.factory.queues["a"] = [LinkRevoked("gone")]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 1)
    scheduled = schedules(worker)["a"].next_due - world.clock.t

    assert scheduled == module.REVOKE_CONFIRM_SECONDS == 900.0
    assert counts(world, "a") == (2, 2)
    assert (world.library("a").status, world.library("a").status_detail) == (
        "degraded",
        "link_revoked",
    )


def test_second_consecutive_revoke_purges_and_keeps_the_library(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("a")
    seed_photos(world, "a", 3)
    cache_dir = seed_cache_dir(world, "a")
    stored = world.library("a").link_token_enc
    worker = world.worker(refresh_seconds=100_000.0)
    caplog.set_level(logging.INFO)

    poll_revoked_twice(world, worker)

    library = world.library("a")
    assert (library.status, library.status_detail) == ("revoked", "link_revoked")
    assert library.link_token_enc == stored  # the encrypted link is kept
    assert counts(world, "a") == (0, 0)
    assert not cache_dir.exists()
    assert "a" not in schedules(worker)
    warning = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "reference library revoked and purged library=a photos=3" in warning


def test_purge_leaves_another_reference_library_and_default_untouched(world: World) -> None:
    world.add("a")
    world.add("b")
    seed_photos(world, "a")
    seed_photos(world, "b")
    world.connection.execute(
        "INSERT INTO photos (library_id, source_path, file_size, width, height,"
        " image_format, modified_at, photo_key, available) VALUES"
        " ('default', '/synthetic/one.jpg', 0, 0, 0, '', '', 'hash-default', 1)"
    )
    world.connection.commit()
    default_cache = world.cache._directory / "default" / "ab"
    default_cache.mkdir(parents=True)
    (default_cache / "x.jpg").write_bytes(b"synthetic")
    b_dir = seed_cache_dir(world, "b")
    a_dir = seed_cache_dir(world, "a")
    worker = world.worker(refresh_seconds=100_000.0)
    world.factory.queues["a"] = [LinkRevoked("gone"), LinkRevoked("gone")]

    for _ in range(50):
        if world.library("a").status == "revoked":
            break
        world.clock.advance(worker.tick(world.connection))

    assert counts(world, "a") == (0, 0)
    assert not a_dir.exists()
    assert counts(world, "b") == (2, 2) and b_dir.exists()
    assert counts(world, "default") == (1, 0) and default_cache.exists()
    assert world.library("b").status != "revoked"


def test_purge_log_has_the_library_id_but_no_token_link_or_asset_id(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("a")
    seed_photos(world, "a")
    stored = world.library("a").link_token_enc
    worker = world.worker(refresh_seconds=100_000.0)
    caplog.set_level(logging.DEBUG)

    poll_revoked_twice(world, worker)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "library=a" in text
    for forbidden in (SECRET, stored or "", "asset-a-0", "https://"):
        assert forbidden not in text


def test_link_off_to_purge_stays_under_two_hours(world: World) -> None:
    # The default interval with jitter, and the 900 s minimum; every seed.
    for interval in (3600.0, 900.0):
        for seed in range(25):
            elapsed = _link_off_to_purge(world, interval, seed)
            assert elapsed < 2 * 3600.0, (interval, seed, elapsed)
            # first poll <= interval x 1.2 after the link goes off, then the 15 min poll
            assert elapsed <= 1.2 * interval + module.REVOKE_CONFIRM_SECONDS + 60.0 + 600.0


def _link_off_to_purge(world: World, interval: float, seed: int) -> float:
    slug = f"l{int(interval)}s{seed}"
    world.add(slug)
    world.factory.queues[slug] = [LinkRevoked("gone"), LinkRevoked("gone")]
    worker = ReferenceSyncWorker(
        world.db_path,
        world.cipher,
        world.cache,
        interval,
        world.state,
        provider_factory=world.factory,
        rng=random.Random(seed),  # noqa: S311 - test seed
        monotonic=world.clock.monotonic,
        wall=world.clock.wall,
        refresh_seconds=100_000.0,
    )
    started = world.clock.t  # the link went off now
    for _ in range(200):
        delay = worker.tick(world.connection)
        if world.library(slug).status == "revoked":
            elapsed = world.clock.t - started
            LibraryRepository(world.connection).remove_with_data(slug)  # room under the cap
            return elapsed
        world.clock.advance(delay)
    raise AssertionError("never purged")


def test_a_good_poll_between_two_revokes_resets_the_count(world: World) -> None:
    world.add("a")
    seed_photos(world, "a")
    world.factory.queues["a"] = [LinkRevoked("gone"), listing(asset("x")), LinkRevoked("gone")]
    worker = world.worker(refresh_seconds=100_000.0)

    world.run_until_polled(worker, 3)

    assert world.library("a").status == "degraded"  # third poll is a first revoke again
    assert counts(world, "a")[0] >= 1
    assert schedules(worker)["a"].next_due - world.clock.t == module.REVOKE_CONFIRM_SECONDS


def test_set_link_between_two_revokes_resets_the_count(world: World) -> None:
    world.add("a")
    seed_photos(world, "a")
    world.factory.queues["a"] = [LinkRevoked("gone"), LinkRevoked("gone")]
    worker = world.worker(refresh_seconds=100_000.0)
    world.run_until_polled(worker, 1)

    LibraryRepository(world.connection).set_link("a", world.cipher.encrypt("a", OTHER_SECRET))
    world.run_until_polled(worker, 2)

    assert world.library("a").status == "degraded"  # a first revoke on the new link
    assert counts(world, "a") == (2, 2)


def test_a_stale_poll_cannot_purge_a_link_set_mid_poll(world: World) -> None:
    world.add("a")
    seed_photos(world, "a")
    stale = world.library("a").link_token_enc
    LibraryRepository(world.connection).set_link("a", world.cipher.encrypt("a", OTHER_SECRET))

    result = LibraryRepository(world.connection).purge_revoked("a", stale)

    assert result is None
    assert counts(world, "a") == (2, 2)
    assert world.library("a").status == "ok"


def test_a_revoked_library_stays_unpolled_until_set_link(world: World) -> None:
    world.add("a")
    worker = world.worker(refresh_seconds=60.0)
    poll_revoked_twice(world, worker)
    calls = len(world.factory.calls)

    for _ in range(10):
        world.clock.advance(worker.tick(world.connection) + 3600.0)
    assert len(world.factory.calls) == calls

    LibraryRepository(world.connection).set_link("a", world.cipher.encrypt("a", SECRET))
    assert world.library("a").status == "ok"
    world.run_until_polled(worker, calls + 1)  # polled again without a restart


def test_sweep_removes_a_folder_left_by_a_crash_after_the_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a")
    seed_photos(world, "a")
    cache_dir = seed_cache_dir(world, "a")
    worker = world.worker(refresh_seconds=100_000.0)
    # The crash: the purge commits, then the folder removal never happens.
    monkeypatch.setattr(DisplayImageCache, "remove_library", lambda self, library_id: False)
    poll_revoked_twice(world, worker)
    monkeypatch.undo()
    assert world.library("a").status == "revoked"
    assert cache_dir.exists()

    worker.tick(world.connection)  # the next tick sweeps

    assert not cache_dir.exists()


def test_sweep_is_idempotent_and_skips_default_and_live_libraries(world: World) -> None:
    world.add("a")
    world.add("b")
    LibraryRepository(world.connection).set_status("a", "revoked", "link_revoked")
    a_dir = seed_cache_dir(world, "a")
    b_dir = seed_cache_dir(world, "b")
    default_dir = seed_cache_dir(world, "default")
    repository = LibraryRepository(world.connection)

    assert module.sweep_revoked_caches(repository, world.cache) == 1
    assert module.sweep_revoked_caches(repository, world.cache) == 0

    assert not a_dir.exists()
    assert b_dir.exists() and default_dir.exists()


def test_fetch_path_link_revoked_never_counts(world: World) -> None:
    # Only sync polls reach the revoke state machine: a LinkRevoked seen by a display fetch
    # leaves the schedule's revoke count and the library untouched.
    world.add("a")
    seed_photos(world, "a")
    worker = world.worker(refresh_seconds=100_000.0)
    world.factory.queues["a"] = [LinkRevoked("gone"), listing(asset("x"))]
    world.run_until_polled(worker, 1)  # one sync revoke: pending confirmation
    pending = schedules(worker)["a"].revoke_link

    LibraryRepository(world.connection).set_status("a", "degraded", "link_revoked")  # fetch path
    world.run_until_polled(worker, 2)

    assert pending is not None
    assert world.library("a").status != "revoked"
    assert counts(world, "a")[0] >= 1


def test_purge_is_idempotent(world: World) -> None:
    world.add("a")
    seed_photos(world, "a")
    repository = LibraryRepository(world.connection)
    link = world.library("a").link_token_enc

    first = repository.purge_revoked("a", link)
    second = repository.purge_revoked("a", link)

    assert first is not None and (first.photos, first.history) == (2, 2)
    assert second is not None and (second.photos, second.history) == (0, 0)
    with pytest.raises(ValueError, match="default"):
        repository.purge_revoked("default", None)


@pytest.mark.parametrize("cap", [0])
def test_decision_with_the_kill_switch_never_starts_the_worker(cap: int) -> None:
    settings = Settings(
        photo_library="/fake/photos",
        reference_sync_enabled=True,
        link_key=SecretStr(KEY_B64),
        max_reference_libraries=cap,
    )

    start, reason = reference_worker_decision(settings, 3)

    assert not start
    assert "FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0" in reason


# --- A failed step never keeps a database lock (#197) -----------------------------------


@pytest.mark.parametrize(("where", "outcome"), [("apply", "failed"), ("library read", "error")])
def test_a_failed_poll_releases_the_connection(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, outcome: str
) -> None:
    world.add("a")
    world.factory.queues["a"] = [listing(asset("asset-1"), complete=True)] * 2
    worker = world.worker(refresh_seconds=100_000.0)
    worker.tick(world.connection)
    world.clock.advance(60.0 + 600.0)

    def leaves_a_transaction_open(*_args: object) -> None:
        world.connection.execute("BEGIN IMMEDIATE")
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        if where == "apply":
            patch.setattr(PhotoRepository, "apply_reference_changes", leaves_a_transaction_open)
        else:
            patch.setattr(LibraryRepository, "get", leaves_a_transaction_open)
        worker.tick(world.connection)

    assert world.state.snapshot()["a"].outcome == outcome
    assert not world.connection.in_transaction
    world.clock.advance(2 * INTERVAL)
    worker.tick(world.connection)
    assert world.state.snapshot()["a"].outcome == "applied"


def test_a_failed_step_releases_the_connection(world: World) -> None:
    worker = world.worker(refresh_seconds=0.01)
    open_at_start: list[bool] = []
    done = threading.Event()

    def tick(connection: sqlite3.Connection) -> float:
        open_at_start.append(connection.in_transaction)
        if len(open_at_start) >= 2:
            done.set()
            return 60.0
        connection.execute("BEGIN IMMEDIATE")
        raise sqlite3.OperationalError("database is locked")

    worker.tick = tick  # type: ignore[method-assign]
    worker.start()
    try:
        assert done.wait(5.0)
    finally:
        worker.stop()

    assert open_at_start == [False, False]
