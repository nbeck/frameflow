"""Photo orchestration service."""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from frameflow.derivatives import DisplayFailures, DisplayImageCache, DisplayImageError
from frameflow.domain import DisplayEvent, Photo, ReferenceSource
from frameflow.history import PhotoNotInLibraryError, RotationHistoryRepository
from frameflow.infrastructure.logging import get_logger
from frameflow.services.display_repeat import DisplayRepeatWindow
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.services.prefetch import Prefetcher
from frameflow.services.reference_fetch import FetchFailed, FetchJob, ReferenceFetcher
from frameflow.storage import PhotoRepository

_logger = get_logger("frameflow.services.photos")

# Serializes selection and history across all concurrent requests. Without this, two
# threads can both read an empty history, both select the same photo, and both write to the
# shared sqlite3 connection simultaneously (which raises InterfaceError on Python 3.14+).
# A reference photo's rendition is fetched with the lock released (ADR-0014, "Fetching
# outside the rotation lock").
_rotation_lock = threading.Lock()
# Every other write to the shared connection takes this lock too, so no transaction
# interleaves with a history write: admin page actions (ADR-0015, AD2b) and each write of a
# local scan (#197).
write_lock = _rotation_lock


@dataclass(frozen=True)
class DisplayImage:
    """A photo chosen for display and the file to serve for it."""

    photo: Photo
    path: Path


@dataclass(frozen=True)
class _Miss:
    """A reference photo selected under the lock whose JPEG must be fetched outside it."""

    photo: Photo
    job: FetchJob


class PhotoService:
    """Application service for photo display workflows."""

    def __init__(
        self,
        photo_repository: PhotoRepository,
        history_repository: RotationHistoryRepository,
        selection_service: PhotoSelectionService,
        display_images: DisplayImageCache | None = None,
        display_failures: DisplayFailures | None = None,
        reference_fetcher: ReferenceFetcher | None = None,
        prefetcher: Prefetcher | None = None,
        repeat_window: DisplayRepeatWindow | None = None,
    ) -> None:
        self._photo_repository = photo_repository
        self._history_repository = history_repository
        self._selection_service = selection_service
        self._display_images = display_images
        self._display_failures = display_failures or DisplayFailures()
        self._reference_fetcher = reference_fetcher
        self._prefetcher = prefetcher
        self._repeat_window = repeat_window

    def get_photo_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        """Return a readable photo in a library by its canonical ID."""
        return self._photo_repository.get_by_id(library_id, photo_id)

    def list_photos(self, library_id: str) -> list[Photo]:
        """Return the library's readable photos."""
        return self._photo_repository.list_all(library_id)

    def get_next_photo(self, library_id: str, client_id: str) -> Photo | None:
        """Return and record the next photo for a client, to be served as its original file.

        Only local photos have an original file: reference photos are skipped, without being
        marked unavailable. Photos whose source file is missing are marked unavailable and
        skipped. Returns None only if no photo can be served.
        """

        served = self._serve_next(library_id, client_id, _original_file, skip_failed=False)
        return served.photo if served else None

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage | None:
        """Return and record the next photo in a library for a display client, as a JPEG.

        The JPEG exists on disk before the display event is recorded. Photos whose source
        file is missing are marked unavailable and skipped; photos that fail to decode are
        recorded in the display failures and skipped. A reference photo with no cached JPEG
        is fetched from its provider outside the rotation lock when a fetcher is set; after
        one failed fetch, or while Apple is paused, only cached photos are picked. Returns
        None only if no photo can be served.

        With a repeat window, a display that asks again within it gets the photo it was just
        served, if that photo is still available and its JPEG still exists: no history, no
        prefetch and no provider call (#177).
        """

        if self._display_images is None:
            raise RuntimeError("PhotoService was created without a display image cache.")
        repeated = self._repeat(library_id, client_id)
        if repeated is not None:
            return repeated
        served = self._serve_next(
            library_id, client_id, self._display_images.get_or_create, skip_failed=True
        )
        if served is not None and self._repeat_window is not None:
            with _rotation_lock:
                self._repeat_window.remember(library_id, client_id, served.photo.id, served.path)
        # After a reference photo, fetch this display's next one in the background (RM6b).
        # Only queues the job: no I/O and no waiting on the request thread.
        if (
            served is not None
            and isinstance(served.photo.source, ReferenceSource)
            and self._reference_fetcher is not None
            and self._prefetcher is not None
        ):
            self._prefetcher.submit(client_id, lambda: self._predict_next(library_id, client_id))
        return served

    def _repeat(self, library_id: str, client_id: str) -> DisplayImage | None:
        """The photo just served to this display, if it may be served again (#177)."""

        window = self._repeat_window
        if window is None:
            return None
        with _rotation_lock:
            recent = window.recent(library_id, client_id)
            if recent is None or not recent.path.exists():
                return None
            photo = self._photo_repository.get_by_id(library_id, recent.photo_id)
        if photo is None:
            return None
        _logger.debug(
            "display repeat library=%s display_id=%s age_ms=%d",
            library_id,
            client_id,
            recent.age_seconds * 1000,
        )
        return DisplayImage(photo=photo, path=recent.path)

    def _serve_next(
        self,
        library_id: str,
        client_id: str,
        prepare: Callable[[Photo], Path],
        *,
        skip_failed: bool,
    ) -> DisplayImage | None:
        # Photos skipped for this request: missing files, photos with no original to serve,
        # and decode or fetch failures.
        skipped_ids: set[str] = set()
        cached_only = False
        while True:
            # 1. Under the lock: select; serve a cached or local photo at once.
            with self._locked_for_write():
                picked = self._pick(
                    library_id, client_id, prepare, skipped_ids, skip_failed, cached_only
                )
            if not isinstance(picked, _Miss):
                return picked

            # 2. Reference miss: fetch and render with the lock released.
            path = self._fetch_and_store(picked)
            if path is None:
                skipped_ids.add(picked.photo.id)
                cached_only = True
                continue

            # 3. Re-take the lock to record history.
            with self._locked_for_write():
                self._record(library_id, client_id, picked.photo)
            return DisplayImage(photo=picked.photo, path=path)

    @contextmanager
    def _locked_for_write(self) -> Iterator[None]:
        """Hold the rotation lock; a failure never leaves the connection in a transaction."""

        with _rotation_lock:
            try:
                yield
            except BaseException:
                self._photo_repository.rollback_if_open()
                raise

    def _pick(
        self,
        library_id: str,
        client_id: str,
        prepare: Callable[[Photo], Path],
        skipped_ids: set[str],
        skip_failed: bool,
        cached_only: bool,
    ) -> DisplayImage | _Miss | None:
        """Select and serve a photo, or return the reference miss to fetch. Lock held."""

        photos = self._photo_repository.list_all(library_id)
        history = self._history_repository.last_displayed_for_client(library_id, client_id)
        fetcher = self._reference_fetcher if skip_failed else None
        if fetcher is not None and fetcher.blocked(library_id):
            cached_only = True

        while True:
            candidates = [
                photo
                for photo in photos
                if photo.id not in skipped_ids
                and not (skip_failed and self._display_failures.contains(photo.id))
                and not (fetcher is not None and cached_only and self._needs_fetch(photo))
            ]
            selected = self._selection_service.next_photo(candidates, history)
            if selected is None:
                return None

            # Only a local photo has a file to check; a reference photo has no path.
            source_path = selected.source_path
            if source_path is not None and not source_path.exists():
                _logger.warning(
                    "Photo file missing, skipping: client_id=%s photo_id=%s path=%s",
                    client_id,
                    selected.id,
                    source_path,
                )
                self._photo_repository.mark_unavailable(library_id, {source_path})
                skipped_ids.add(selected.id)
                continue

            if fetcher is not None and self._needs_fetch(selected):
                try:
                    return _Miss(selected, fetcher.prepare(selected))
                except FetchFailed as exc:
                    self._fetch_failed(selected, exc, 0.0)
                    skipped_ids.add(selected.id)
                    cached_only = True
                    continue

            try:
                path = prepare(selected)
            except _NoOriginalFileError:
                skipped_ids.add(selected.id)
                continue
            except DisplayImageError as exc:
                _logger.warning(
                    "Display image generation failed, skipping: client_id=%s photo_id=%s"
                    " path=%s error=%s",
                    client_id,
                    selected.id,
                    source_path,
                    exc,
                )
                self._display_failures.record(selected, exc.error_type)
                skipped_ids.add(selected.id)
                continue

            # A reference photo's JPEG mtime is its "last served" time for the cache cap.
            # If the file was evicted since cached() saw it, the next round sees a miss.
            if (
                source_path is None
                and self._display_images is not None
                and not self._display_images.touch(path)
            ):
                continue

            self._record(library_id, client_id, selected)
            return DisplayImage(photo=selected, path=path)

    def _needs_fetch(self, photo: Photo) -> bool:
        """A reference photo whose display JPEG is not cached yet."""

        return (
            photo.source_path is None
            and self._display_images is not None
            and self._display_images.cached(photo) is None
        )

    def _fetch_and_store(self, miss: _Miss) -> Path | None:
        """Fetch, render and store a reference photo's JPEG; None if it cannot be served.

        Runs without the rotation lock. Raises OSError if the JPEG cannot be written.
        """

        fetcher, cache = self._reference_fetcher, self._display_images
        if fetcher is None or cache is None:  # _pick returns a miss only when both are set
            raise RuntimeError("PhotoService has no reference fetcher or display image cache.")
        started = time.monotonic()
        try:
            data = fetcher.fetch(miss.job)
        except FetchFailed as exc:
            self._fetch_failed(miss.photo, exc, _ms_since(started))
            return None
        fetch_ms = _ms_since(started)

        rendered = time.monotonic()
        try:
            jpeg = cache.render_bytes(data)
        except DisplayImageError:
            self._fetch_failed(miss.photo, FetchFailed("render_error"), fetch_ms)
            return None
        path = cache.store(miss.photo, jpeg)
        cache.evict_library(miss.photo.library_id, keep=path)
        _logger.info(
            "display fetch library=%s outcome=ok fetch_ms=%d render_ms=%d bytes=%d",
            miss.photo.library_id,
            fetch_ms,
            _ms_since(rendered),
            len(data),
        )
        return path

    def _predict_next(self, library_id: str, client_id: str) -> None:
        """Fetch and cache the display's likely next pick. Runs on the prefetch thread.

        Writes no history and records no failure: a failed or wrong prediction costs one
        rendition call, and the next request serves on the normal path. Throttled still
        sets the shared pause (in the fetcher). The rotation lock is held only to read and
        prepare, never during the fetch, render, store or eviction.
        """

        fetcher, cache = self._reference_fetcher, self._display_images
        if fetcher is None or cache is None or fetcher.blocked(library_id):
            return
        started = time.monotonic()
        fetch_ms = 0.0
        try:
            with _rotation_lock:
                miss = self._predicted_miss(library_id, client_id, fetcher)
            if miss is None:
                return
            started = time.monotonic()
            data = fetcher.fetch_inline(miss.job)
            fetch_ms = _ms_since(started)
            rendered = time.monotonic()
            path = cache.store(miss.photo, cache.render_bytes(data))
            cache.evict_library(library_id, keep=path)
        except FetchFailed as exc:
            outcome = exc.outcome
        except DisplayImageError:
            outcome = "render_error"
        except OSError:
            outcome = "store_error"
        except Exception:
            outcome = "error"
        else:
            _logger.info(
                "display prefetch library=%s outcome=ok fetch_ms=%d render_ms=%d bytes=%d",
                library_id,
                fetch_ms,
                _ms_since(rendered),
                len(data),
            )
            return
        # Library ID only: never the photo ID, asset ID, URL or token.
        _logger.info(
            "display prefetch library=%s outcome=%s fetch_ms=%d",
            library_id,
            outcome,
            fetch_ms or _ms_since(started),
        )

    def _predicted_miss(
        self, library_id: str, client_id: str, fetcher: ReferenceFetcher
    ) -> _Miss | None:
        """The display's next pick if it is a reference photo with no cached JPEG. Lock held.

        Reads only: a photo with a missing file is skipped, not marked unavailable.
        """

        photos = self._photo_repository.list_all(library_id)
        history = self._history_repository.last_displayed_for_client(library_id, client_id)
        candidates = [
            photo
            for photo in photos
            if not self._display_failures.contains(photo.id)
            and not (photo.source_path is not None and not photo.source_path.exists())
        ]
        selected = self._selection_service.next_photo(candidates, history)
        if selected is None or not self._needs_fetch(selected):
            return None
        return _Miss(selected, fetcher.prepare(selected, lane="prefetch"))

    def _fetch_failed(self, photo: Photo, exc: FetchFailed, fetch_ms: float) -> None:
        # Library ID only: never the photo ID, asset ID, URL or token.
        _logger.warning(
            "display fetch library=%s outcome=%s fetch_ms=%d",
            photo.library_id,
            exc.outcome,
            fetch_ms,
        )
        if exc.record:
            self._display_failures.record(photo, f"FetchFailed:{exc.outcome}")

    def _record(self, library_id: str, client_id: str, photo: Photo) -> None:
        """Record a display event. Lock held."""

        try:
            self._history_repository.record(
                library_id,
                DisplayEvent(
                    photo_id=photo.id,
                    client_id=client_id,
                    displayed_at=datetime.now(UTC),
                ),
            )
        except PhotoNotInLibraryError:
            # The photo left the library after it was selected (for example, sync deleted
            # its row). The file is already prepared, so serve it anyway.
            _logger.warning(
                "Photo left the library before its display was recorded;"
                " history not written: photo_id=%s",
                photo.id,
            )


def _ms_since(started: float) -> float:
    return (time.monotonic() - started) * 1000


class _NoOriginalFileError(Exception):
    """Raised by _original_file for a photo that has no local original (a reference photo)."""


def _original_file(photo: Photo) -> Path:
    if photo.source_path is None:
        raise _NoOriginalFileError(photo.id)
    return photo.source_path
