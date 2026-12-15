"""Request-path rendition fetches for reference photos (ADR-0014, RM6a).

A display request whose reference photo has no cached JPEG asks the provider for one
rendition. The link is decrypted only to build the library's provider and is never logged;
log lines carry the library ID and timings only, never a photo ID, asset ID, URL or token.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Literal, Protocol

from frameflow.domain import Library, Photo, ReferenceSource
from frameflow.infrastructure.logging import get_logger
from frameflow.providers import (
    CloudKitProvider,
    ReferenceProvider,
    ReferenceProviderError,
    ReferenceState,
    SharedStreamsProvider,
    Throttled,
)
from frameflow.security import LinkCipher, LinkCryptoError
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository

_logger = get_logger("frameflow.services.reference_fetch")

FETCH_TIMEOUT_SECONDS = 10.0
FETCH_WORKERS = 2
MIN_PAUSE_SECONDS = 60.0  # same floor as the sync worker's throttle pause

# (library row, decrypted link token) -> that library's provider.
ProviderFactory = Callable[[Library, str], ReferenceProvider]

# Each lane has its own provider and lock per library, so a prefetch never makes a display's
# real miss wait behind it (RM6b).
Lane = Literal["serve", "prefetch"]


def reference_provider_factory(budget: RequestBudget | None = None) -> ProviderFactory:
    """Return the default provider factory, used by the sync worker and the fetcher.

    It builds the provider library.provider names; each provider counts every request on
    budget. An "ss" provider starts at the partition host stored in provider_state; state
    that cannot be read gives the host computed from the token. Any other provider value
    raises ValueError with fixed text.
    """

    def build(library: Library, link_token: str) -> ReferenceProvider:
        on_request = partial(budget.record, library.id) if budget is not None else None
        if library.provider == "ck":
            return CloudKitProvider(library.id, link_token, on_request=on_request)
        if library.provider == "ss":
            try:
                host = ReferenceState.from_json(library.provider_state).partition_host
            except ValueError:
                host = None
            return SharedStreamsProvider(
                library.id, link_token, partition_host=host, on_request=on_request
            )
        raise ValueError("unknown reference provider")

    return build


class PauseStore(Protocol):
    """Where a pause is kept across restarts (storage.ApplePauseStore)."""

    def load(self) -> tuple[datetime, str] | None: ...

    def extend(self, until: datetime, reason: str) -> None: ...


class ApplePause:
    """One pause on every Apple call, shared by the sync worker and displays.

    Whoever is throttled first sets it; both stop calling Apple until it ends. In memory on
    the monotonic clock, and also written to the apple_pause row once a store is attached, so a
    restart does not forget it (RM7a). Reads never touch the database.
    """

    def __init__(
        self,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._monotonic = monotonic
        self._wall = wall
        self._lock = threading.Lock()
        self._until: float | None = None
        self._store: PauseStore | None = None

    def attach_store(self, store: PauseStore) -> None:
        """Keep every later pause in store, and apply a pause it already holds.

        An expired or missing row is ignored. A store that cannot be read is logged and
        skipped: the pause still works in memory.
        """

        self._store = store
        try:
            stored = store.load()
        except Exception as exc:  # a locked or missing table must not stop startup
            _logger.warning("Apple pause could not be loaded: %s", type(exc).__name__)
            return
        if stored is None:
            return
        remaining = (stored[0] - self._wall()).total_seconds()
        if remaining > 0:
            self._extend_memory(remaining)
            _logger.info("Apple paused for %.0fs more (reloaded after restart)", remaining)

    def pause_for(self, seconds: float, reason: str = "throttled") -> float:
        """Pause for at least `seconds` from now (never shortens a longer pause).

        Returns the monotonic time the pause ends. With a store attached, the end is also
        written there (a failed write is logged; the in-memory pause still holds).
        """

        until = self._extend_memory(seconds)
        store = self._store
        if store is not None:
            try:
                store.extend(self._wall() + timedelta(seconds=seconds), reason)
            except Exception as exc:
                _logger.warning("Apple pause could not be stored: %s", type(exc).__name__)
        return until

    def _extend_memory(self, seconds: float) -> float:
        with self._lock:
            until = self._monotonic() + seconds
            if self._until is None or until > self._until:
                self._until = until
            return self._until

    def paused_until(self) -> float | None:
        """Return the monotonic time the pause ends, or None when no pause is active."""

        with self._lock:
            if self._until is not None and self._monotonic() >= self._until:
                self._until = None
            return self._until

    def active(self) -> bool:
        return self.paused_until() is not None

    def ends_at(self) -> datetime | None:
        """Return when the pause ends as a UTC wall-clock time, or None when none is active."""

        until = self.paused_until()
        if until is None:
            return None
        remaining = max(0.0, until - self._monotonic())
        return self._wall() + timedelta(seconds=remaining)


_apple_pause = ApplePause()


def get_apple_pause() -> ApplePause:
    """Return the process-wide Apple pause."""

    return _apple_pause


class FetchFailed(Exception):  # noqa: N818 - "failed" reads better than "Error" here
    """A rendition could not be fetched. outcome is a short fixed word for logs.

    record is False when the photo itself is fine (the pause is active or was just set), so
    it must not go into the display failure set.
    """

    def __init__(self, outcome: str, *, record: bool = True) -> None:
        super().__init__(outcome)
        self.outcome = outcome
        self.record = record


@dataclass
class _Provider:
    updated_at: datetime | None
    provider: ReferenceProvider
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class FetchJob:
    """One prepared fetch: the library's provider and the asset to ask it for.

    rendition_checksum is the checksum stored for the photo's display rendition. "ss" picks
    the rendition by it; "ck" ignores it.
    """

    library_id: str
    entry: _Provider = field(repr=False)
    asset_id: str = field(repr=False)
    rendition_checksum: str | None = field(default=None, repr=False)


class ReferenceFetcher:
    """Fetch one rendition for a reference photo, with a timeout, on a small thread pool.

    prepare() reads the library row and must run where the shared connection may be used
    (under the rotation lock). fetch() makes the network call and runs outside it.
    """

    def __init__(
        self,
        libraries: LibraryRepository,
        cipher: LinkCipher,
        pause: ApplePause,
        *,
        provider_factory: ProviderFactory | None = None,
        timeout: float = FETCH_TIMEOUT_SECONDS,
        budget: RequestBudget | None = None,
    ) -> None:
        self._libraries = libraries
        self._cipher = cipher
        self._pause = pause
        self._budget = budget
        self._provider_factory = (
            provider_factory if provider_factory is not None else reference_provider_factory(budget)
        )
        self._timeout = timeout
        self._lock = threading.Lock()
        self._providers: dict[tuple[str, Lane], _Provider] = {}
        self._executor: ThreadPoolExecutor | None = None

    @property
    def pause(self) -> ApplePause:
        return self._pause

    def blocked(self, library_id: str) -> bool:
        """True while no Apple call may start for the library: paused, or a budget is spent.

        Selection then serves cached photos only.
        """

        return self._pause.active() or self._budget_spent(library_id)

    def _budget_spent(self, library_id: str) -> bool:
        return self._budget is not None and not self._budget.allows(library_id)

    def prepare(self, photo: Photo, *, lane: Lane = "serve") -> FetchJob:
        """Return a job for the photo's rendition, reusing the library's provider in this lane.

        The provider is rebuilt when the library row's updated_at changes (a replaced link,
        a status change). Raises FetchFailed if Apple is paused, the link is unusable or the
        factory refuses the library (outcome "provider").
        """

        if not isinstance(photo.source, ReferenceSource):
            raise ValueError("only a reference photo has a rendition to fetch")
        if self._pause.active():
            raise FetchFailed("paused", record=False)
        if self._budget_spent(photo.library_id):
            raise FetchFailed("budget", record=False)
        library = self._libraries.get(photo.library_id)
        if library is None or library.provider == "local" or not library.link_token_enc:
            raise FetchFailed("no_link")
        with self._lock:
            entry = self._providers.get((library.id, lane))
            if entry is None or entry.updated_at != library.updated_at:
                try:
                    token = self._cipher.decrypt(library.id, library.link_token_enc)
                except LinkCryptoError:
                    raise FetchFailed("link_key") from None
                provider: ReferenceProvider | None
                try:
                    provider = self._provider_factory(library, token)
                except ValueError:
                    # A provider or token the factory refuses. Its text is dropped, and the
                    # raise below happens outside this handler so nothing is chained.
                    provider = None
                finally:
                    del token
                if provider is None:
                    raise FetchFailed("provider")
                entry = _Provider(library.updated_at, provider)
                self._providers[(library.id, lane)] = entry
        return FetchJob(
            library.id, entry, photo.source.provider_asset_id, photo.source.rendition_checksum
        )

    def fetch(self, job: FetchJob) -> bytes:
        """Return the rendition's bytes, waiting at most the timeout.

        Throttled sets the shared pause (FetchFailed with record=False). Every other provider
        error, an unexpected error and the timeout raise FetchFailed. A call still running
        at the timeout finishes in the background and its result is dropped.
        """

        if self._pause.active():
            raise FetchFailed("paused", record=False)
        if self._budget_spent(job.library_id):
            raise FetchFailed("budget", record=False)
        future: Future[bytes] = self._pool().submit(self._call, job)
        try:
            return future.result(timeout=self._timeout)
        except FutureTimeoutError:
            raise FetchFailed("timeout") from None

    def fetch_inline(self, job: FetchJob) -> bytes:
        """Return the rendition's bytes, calling the provider on the caller's thread.

        For the prefetch thread (RM6b): it never takes a serve pool worker. The provider's
        own per-request timeout bounds the call. Errors are raised as in fetch().
        """

        if self._pause.active():
            raise FetchFailed("paused", record=False)
        if self._budget_spent(job.library_id):
            raise FetchFailed("budget", record=False)
        return self._call(job)

    def close(self) -> None:
        """Stop the thread pool without waiting for calls in flight."""

        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=FETCH_WORKERS, thread_name_prefix="frameflow-fetch"
                )
            return self._executor

    def _call(self, job: FetchJob) -> bytes:
        # One call per provider at a time: a provider instance keeps its access token and
        # counters in plain attributes.
        try:
            with job.entry.lock:
                return job.entry.provider.fetch_rendition(
                    job.asset_id, rendition_checksum=job.rendition_checksum
                )
        except Throttled as exc:
            seconds = max(exc.retry_after, MIN_PAUSE_SECONDS)
            self._pause.pause_for(seconds)
            _logger.warning(
                "display fetch library=%s throttled; Apple paused for %.0fs",
                job.library_id,
                seconds,
            )
            raise FetchFailed("throttled", record=False) from None
        except ReferenceProviderError as exc:
            raise FetchFailed(_outcome(type(exc).__name__)) from None
        except Exception:
            raise FetchFailed("error") from None


def _outcome(name: str) -> str:
    """LinkRevoked -> link_revoked, for the fixed outcome word in log lines."""

    return "".join(f"_{c.lower()}" if c.isupper() else c for c in name).lstrip("_")
