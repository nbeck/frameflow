"""Reference sync worker (ADR-0014, RM5c).

One daemon thread polls every reference library on its own schedule. It opens its own
SQLite connection, decrypts each link only for the poll that needs it, and never logs a
token, link, URL or provider asset ID. Off unless FRAMEFLOW_REFERENCE_SYNC_ENABLED=true.
"""

from __future__ import annotations

import random
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from frameflow.config import Settings, link_key
from frameflow.derivatives import DisplayImageCache
from frameflow.domain import Library
from frameflow.infrastructure.logging import get_logger, redact_secrets
from frameflow.security import LinkCipher, LinkCryptoError
from frameflow.services import ReferenceSynchronizer, ReferenceSyncOutcome, ReferenceSyncResult
from frameflow.services.reference_fetch import (
    ApplePause,
    ProviderFactory,
    reference_provider_factory,
)
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import (
    BUSY_TIMEOUT_SECONDS,
    LibraryRepository,
    open_existing,
    rollback_if_open,
)

_logger = get_logger("frameflow.workers.reference_sync")

# Every URL is dropped from a logged error, signed or not (the worker's logs must hold no
# https:// at all).
_ANY_URL = re.compile(r"https?://\S+", re.IGNORECASE)

FULL_RELIST_SECONDS = 24 * 60 * 60
JITTER = 0.2  # each next poll is interval x uniform(0.8, 1.2)
FIRST_POLL_DELAY_SECONDS = 60.0  # nothing is polled in the first minute after startup
MAX_STAGGER_SECONDS = 600.0  # first polls spread over at most ten minutes
MIN_THROTTLE_PAUSE_SECONDS = 60.0
MIN_WAIT_SECONDS = 1.0
# A first LinkRevoked schedules one confirming poll this long after. Two in a row purge the
# library, so link-off to purge is at most one interval x 1.2 + this (RM7b).
REVOKE_CONFIRM_SECONDS = 15 * 60.0
REVOKED_STATUS = "revoked"
LINK_KEY_DETAIL = "link_key"
FAILED_DETAIL = "error"


@dataclass(frozen=True)
class LibrarySyncReport:
    """The last poll of one reference library, for /status. Holds no link or asset ID."""

    outcome: str
    finished_at: datetime
    skipped_videos: int = 0
    skipped_live_video_parts: int = 0


class ReferenceSyncState:
    """In-memory record of each reference library's last poll (lost on restart)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reports: dict[str, LibrarySyncReport] = {}

    def record(
        self,
        library_id: str,
        outcome: str,
        finished_at: datetime,
        result: ReferenceSyncResult | None = None,
    ) -> None:
        """Store a poll's outcome. Skipped counts come from listings only: a poll with no
        listing (throttled, failed, ...) keeps the previous counts."""

        with self._lock:
            previous = self._reports.get(library_id)
            if result is not None and result.outcome in (
                ReferenceSyncOutcome.APPLIED,
                ReferenceSyncOutcome.HELD_ANOMALY,
            ):
                videos, parts = result.skipped_videos, result.skipped_live_video_parts
            elif previous is not None:
                videos, parts = previous.skipped_videos, previous.skipped_live_video_parts
            else:
                videos, parts = 0, 0
            self._reports[library_id] = LibrarySyncReport(outcome, finished_at, videos, parts)

    def forget(self, library_id: str) -> None:
        with self._lock:
            self._reports.pop(library_id, None)

    def snapshot(self) -> dict[str, LibrarySyncReport]:
        with self._lock:
            return dict(self._reports)


_reference_sync_state = ReferenceSyncState()


def get_reference_sync_state() -> ReferenceSyncState:
    """Return the shared in-memory reference sync state."""

    return _reference_sync_state


def reference_worker_decision(settings: Settings, reference_count: int) -> tuple[bool, str]:
    """Return (start, reason). The worker starts only when it is enabled, a link key is
    set and at least one reference library exists; otherwise no Apple call is made."""

    if settings.max_reference_libraries == 0:
        return False, "reference mode is off (FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0)"
    if not settings.reference_sync_enabled:
        return False, "FRAMEFLOW_REFERENCE_SYNC_ENABLED is false"
    if link_key(settings) is None:
        return False, "FRAMEFLOW_LINK_KEY is not set"
    if reference_count == 0:
        return False, "no reference libraries"
    return True, "enabled"


def sweep_revoked_caches(repository: LibraryRepository, cache: DisplayImageCache) -> int:
    """Remove the cache folder of every revoked reference library; return how many went.

    Idempotent. Heals a crash between a purge's commit and its folder removal (RM7b). The
    default (local) library is never listed here and never removed.
    """

    removed = 0
    for library in repository.reference_libraries():
        if library.status == REVOKED_STATUS and cache.remove_library(library.id):
            removed += 1
    if removed:
        _logger.info("Reference cache sweep removed %d revoked library folder(s)", removed)
    return removed


@dataclass
class _Schedule:
    next_due: float
    last_full: float | None = None  # monotonic time of the last applied full re-list
    # The stored link a LinkRevoked was seen on in the last poll (set only by that poll, so
    # any other outcome clears it). A second LinkRevoked on the same link purges; a changed
    # link (set-link) starts the count again.
    revoke_link: str | None = None
    next_in: float | None = None  # overrides the usual interval after this poll


class ReferenceSyncWorker:
    """Daemon thread that polls each reference library about once per interval.

    - First polls start a minute after startup and are spread over min(interval, 10 min).
    - Each next poll is interval x uniform(0.8, 1.2) after the last one.
    - The first poll after startup, then one every 24 hours, is a full re-list.
    - A throttled poll pauses every library until the provider's retry time (at least 60 s).
      The pause is shared with display fetches: a throttle seen by either stops both. It is
      stored in the database, so a restart keeps it (RM7a).
    - A library whose Apple request budget is spent (its own, or the global one) is not
      polled until the budget frees; the poll is moved there (RM7a).
    - One library failing never stops the others, and the local SyncLoop is separate.
    """

    def __init__(
        self,
        database_path: Path,
        cipher: LinkCipher,
        cache: DisplayImageCache,
        interval_seconds: float,
        state: ReferenceSyncState,
        *,
        provider_factory: ProviderFactory | None = None,
        pause: ApplePause | None = None,
        budget: RequestBudget | None = None,
        rng: random.Random | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        refresh_seconds: float = 60.0,
    ) -> None:
        self._database_path = database_path
        self._cipher = cipher
        self._cache = cache
        self._interval = float(interval_seconds)
        self._state = state
        self._budget = budget
        self._provider_factory = (
            provider_factory if provider_factory is not None else reference_provider_factory(budget)
        )
        self._rng = rng or random.Random()  # noqa: S311 - scheduling jitter, not crypto
        self._monotonic = monotonic
        self._wall = wall
        self._refresh_seconds = refresh_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._schedules: dict[str, _Schedule] = {}
        self._next_refresh: float | None = None
        # Its own pause on the worker's clock unless the shared one is passed in (the app).
        self._pause = pause if pause is not None else ApplePause(monotonic)
        self.connection_id: int | None = None  # id() of the worker's connection, for tests

    # Thread lifecycle -----------------------------------------------------------------

    def start(self) -> None:
        """Start the worker thread. A second call while it runs is a no-op."""

        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="frameflow-reference-sync"
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the worker to stop and wait up to timeout seconds for its thread.

        A poll in flight is not interrupted. One that ends within the timeout finishes
        first. A longer one (a legacy album listing may take up to 60 s) is left behind: it
        finishes on its own, or dies with the daemon thread when the process exits.
        """

        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                _logger.warning("Reference sync worker did not stop within %.0fs", timeout)
            self._thread = None
        _logger.info("Reference sync worker stopped")

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    def _run(self) -> None:
        try:
            connection = open_existing(self._database_path, timeout=BUSY_TIMEOUT_SECONDS)
        except Exception as exc:
            _logger.error(
                "Reference sync worker could not open the database: %s", type(exc).__name__
            )
            return
        self.connection_id = id(connection)
        try:
            while not self._stop_event.is_set():
                try:
                    delay = self.tick(connection)
                except Exception as exc:  # never let the loop die; retried next minute
                    rollback_if_open(connection)
                    _logger.error(
                        "Reference sync worker step failed: %s: %s",
                        type(exc).__name__,
                        _safe(str(exc), ()),
                    )
                    delay = self._refresh_seconds
                self._stop_event.wait(delay)
        finally:
            connection.close()

    # Scheduling -----------------------------------------------------------------------

    def tick(self, connection: sqlite3.Connection) -> float:
        """Run every poll that is due and return seconds until the next thing to do."""

        now = self._monotonic()
        if self._next_refresh is None or now >= self._next_refresh:
            self._refresh(connection, now)
            self._next_refresh = now + self._refresh_seconds

        # Every tick, paused or not: a crash after a purge's commit leaves a folder to remove.
        sweep_revoked_caches(LibraryRepository(connection), self._cache)

        if not self._pause.active():
            synchronizer = ReferenceSynchronizer(connection, self._cache, clock=self._wall)
            repository = LibraryRepository(connection)
            due = sorted(
                (s.next_due, library_id)
                for library_id, s in self._schedules.items()
                if s.next_due <= now
            )
            for _, library_id in due:
                if self._stop_event.is_set() or self._pause.active():
                    break
                if self._budget_spent(library_id, now):
                    continue
                self._poll(repository, synchronizer, library_id)
                # _poll reports its own failures; none may hold a lock until the next poll.
                rollback_if_open(connection)

        return self._delay(self._monotonic())

    def _budget_spent(self, library_id: str, now: float) -> bool:
        """True (and the poll moved to when the budget frees) if library_id may not poll now."""

        if self._budget is None:
            return False
        scope = self._budget.exhausted(library_id)
        if scope is None:
            return False
        wait = max(self._budget.wait_seconds(library_id), MIN_WAIT_SECONDS)
        self._schedules[library_id].next_due = now + wait
        _logger.warning(
            "Reference sync %s held: %s Apple request budget spent; next try in %.0fs",
            library_id,
            scope,
            wait,
        )
        return True

    def _refresh(self, connection: sqlite3.Connection, now: float) -> None:
        # A revoked library stays unpolled until `library set-link` makes it "ok" again.
        ids = [
            library.id
            for library in LibraryRepository(connection).reference_libraries()
            if library.status != REVOKED_STATUS
        ]
        for gone in set(self._schedules) - set(ids):
            del self._schedules[gone]
            self._state.forget(gone)
        new = [library_id for library_id in ids if library_id not in self._schedules]
        window = min(self._interval, MAX_STAGGER_SECONDS)
        for index, library_id in enumerate(new):
            offset = (index + self._rng.random()) * window / len(new)
            self._schedules[library_id] = _Schedule(now + FIRST_POLL_DELAY_SECONDS + offset)

    def _delay(self, now: float) -> float:
        candidates = [self._next_refresh if self._next_refresh is not None else now]
        paused_until = self._pause.paused_until()
        if paused_until is not None:
            candidates.append(paused_until)
        else:
            candidates.extend(s.next_due for s in self._schedules.values())
        return max(MIN_WAIT_SECONDS, min(candidates) - now)

    # One poll -------------------------------------------------------------------------

    def _poll(
        self,
        repository: LibraryRepository,
        synchronizer: ReferenceSynchronizer,
        library_id: str,
    ) -> None:
        schedule = self._schedules[library_id]
        started = self._monotonic()
        token: str | None = None
        previous_revoke = schedule.revoke_link
        schedule.revoke_link = None  # only a LinkRevoked in this poll sets it again
        schedule.next_in = None
        try:
            library = repository.get(library_id)
            if library is None or library.provider == "local" or library.status == REVOKED_STATUS:
                self._schedules.pop(library_id, None)
                self._state.forget(library_id)
                return
            token = self._decrypt(repository, library)
            if token is None:
                self._state.record(library_id, LINK_KEY_DETAIL, self._wall())
            else:
                full = schedule.last_full is None or (
                    started - schedule.last_full >= FULL_RELIST_SECONDS
                )
                result = self._sync(synchronizer, library, token, full)
                self._after(library_id, schedule, result, started, full)
                if result.outcome is ReferenceSyncOutcome.LINK_REVOKED:
                    self._on_link_revoked(repository, library, schedule, confirming=previous_revoke)
        except Exception as exc:  # one library's failure never stops the others
            _logger.warning(
                "Reference sync %s failed: %s: %s",
                library_id,
                type(exc).__name__,
                _safe(str(exc), (token,)),
            )
            self._state.record(library_id, FAILED_DETAIL, self._wall())
        finally:
            token = None
            if library_id in self._schedules:
                wait = schedule.next_in if schedule.next_in is not None else self._next_interval()
                self._schedules[library_id].next_due = self._monotonic() + wait

    def _decrypt(self, repository: LibraryRepository, library: Library) -> str | None:
        if not library.link_token_enc:
            reason = "no stored link"
        else:
            try:
                return self._cipher.decrypt(library.id, library.link_token_enc)
            except LinkCryptoError as exc:
                reason = type(exc).__name__
        repository.set_status(
            library.id,
            "degraded",
            LINK_KEY_DETAIL,
            expected_link_token_enc=library.link_token_enc,
        )
        _logger.warning(
            "Reference sync %s: link cannot be decrypted (%s); library degraded",
            library.id,
            reason,
        )
        return None

    def _sync(
        self,
        synchronizer: ReferenceSynchronizer,
        library: Library,
        token: str,
        full: bool,
    ) -> ReferenceSyncResult:
        provider = self._provider_factory(library, token)
        try:
            return synchronizer.sync(library, provider, full_relist=full, secrets=(token,))
        finally:
            del provider

    def _after(
        self,
        library_id: str,
        schedule: _Schedule,
        result: ReferenceSyncResult,
        started: float,
        full: bool,
    ) -> None:
        self._state.record(library_id, result.outcome.value, self._wall(), result)
        if result.outcome is ReferenceSyncOutcome.APPLIED and full:
            schedule.last_full = started
        elif result.outcome is ReferenceSyncOutcome.THROTTLED:
            seconds = MIN_THROTTLE_PAUSE_SECONDS
            if result.throttled_until is not None:
                remaining = (result.throttled_until - self._wall()).total_seconds()
                seconds = max(seconds, remaining)
            self._pause.pause_for(seconds)
            _logger.warning(
                "Reference sync paused for every library for %.0fs (throttled)", seconds
            )
        elif result.outcome is ReferenceSyncOutcome.LIBRARY_GONE:
            self._schedules.pop(library_id, None)
            self._state.forget(library_id)
        elif result.outcome is ReferenceSyncOutcome.APPLIED:
            _logger.info(
                "Reference sync %s: applied (+%d ~%d -%d)",
                library_id,
                result.inserted + result.reappeared,
                result.updated,
                result.removed_kept + result.removed_deleted,
            )

    def _on_link_revoked(
        self,
        repository: LibraryRepository,
        library: Library,
        schedule: _Schedule,
        confirming: str | None,
    ) -> None:
        """First LinkRevoked: confirm in 15 minutes. Second in a row on the same link: purge.

        The synchronizer already wrote degraded/link_revoked (guarded by the link). Only sync
        polls reach here; a fetch or prefetch LinkRevoked never counts (RM7b). The purge
        commits first and removes the cache folder after; a crash between leaves a folder
        the next sweep removes.
        """

        link = library.link_token_enc
        if confirming is None or confirming != link:
            schedule.revoke_link = link
            schedule.next_in = REVOKE_CONFIRM_SECONDS
            return
        counts = repository.purge_revoked(library.id, link)
        if counts is None:  # set-link ran meanwhile: that link starts fresh
            return
        _logger.warning(
            "reference library revoked and purged library=%s photos=%d",
            library.id,
            counts.photos,
        )
        self._schedules.pop(library.id, None)
        self._state.forget(library.id)
        self._cache.remove_library(library.id)

    def _next_interval(self) -> float:
        return self._interval * self._rng.uniform(1 - JITTER, 1 + JITTER)


def _safe(text: str, secrets: tuple[str | None, ...]) -> str:
    return _ANY_URL.sub("<redacted-url>", redact_secrets(text, secrets))
