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
from datetime import datetime
from typing import Literal

from frameflow.domain import Photo, ReferenceSource
from frameflow.infrastructure.logging import get_logger
from frameflow.providers import ReferenceProvider, ReferenceProviderError, Throttled
from frameflow.providers.cloudkit import CloudKitProvider
from frameflow.security import LinkCipher, LinkCryptoError
from frameflow.storage import LibraryRepository

_logger = get_logger("frameflow.services.reference_fetch")

FETCH_TIMEOUT_SECONDS = 10.0
FETCH_WORKERS = 2
MIN_PAUSE_SECONDS = 60.0  # same floor as the sync worker's throttle pause

ProviderFactory = Callable[[str, str], ReferenceProvider]

# Each lane has its own provider and lock per library, so a prefetch never makes a display's
# real miss wait behind it (RM6b).
Lane = Literal["serve", "prefetch"]


def _cloudkit_provider(library_id: str, link_token: str) -> ReferenceProvider:
    return CloudKitProvider(library_id, link_token)


class ApplePause:
    """One in-memory pause on every Apple call, shared by the sync worker and displays.

    Whoever is throttled first sets it; both stop calling Apple until it ends. Kept in
    memory only: storing it in the apple_pause table is RM7.
    """

    def __init__(self, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._until: float | None = None

    def pause_for(self, seconds: float) -> float:
        """Pause for at least `seconds` from now (never shortens a longer pause).

        Returns the monotonic time the pause ends.
        """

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
    """One prepared fetch: the library's provider and the asset to ask it for."""

    library_id: str
    entry: _Provider = field(repr=False)
    asset_id: str = field(repr=False)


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
        provider_factory: ProviderFactory = _cloudkit_provider,
        timeout: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self._libraries = libraries
        self._cipher = cipher
        self._pause = pause
        self._provider_factory = provider_factory
        self._timeout = timeout
        self._lock = threading.Lock()
        self._providers: dict[tuple[str, Lane], _Provider] = {}
        self._executor: ThreadPoolExecutor | None = None

    @property
    def pause(self) -> ApplePause:
        return self._pause

    def prepare(self, photo: Photo, *, lane: Lane = "serve") -> FetchJob:
        """Return a job for the photo's rendition, reusing the library's provider in this lane.

        The provider is rebuilt when the library row's updated_at changes (a replaced link,
        a status change). Raises FetchFailed if Apple is paused or the link is unusable.
        """

        if not isinstance(photo.source, ReferenceSource):
            raise ValueError("only a reference photo has a rendition to fetch")
        if self._pause.active():
            raise FetchFailed("paused", record=False)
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
                try:
                    entry = _Provider(library.updated_at, self._provider_factory(library.id, token))
                finally:
                    del token
                self._providers[(library.id, lane)] = entry
        return FetchJob(library.id, entry, photo.source.provider_asset_id)

    def fetch(self, job: FetchJob) -> bytes:
        """Return the rendition's bytes, waiting at most the timeout.

        Throttled sets the shared pause (FetchFailed with record=False). Every other provider
        error, an unexpected error and the timeout raise FetchFailed. A call still running
        at the timeout finishes in the background and its result is dropped.
        """

        if self._pause.active():
            raise FetchFailed("paused", record=False)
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
                return job.entry.provider.fetch_rendition(job.asset_id)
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
