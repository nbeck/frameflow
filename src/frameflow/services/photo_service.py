"""Photo orchestration service."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from frameflow.derivatives import DisplayFailures, DisplayImageCache, DisplayImageError
from frameflow.domain import DisplayEvent, Photo
from frameflow.history import PhotoNotInLibraryError, RotationHistoryRepository
from frameflow.infrastructure.logging import get_logger
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository

_logger = get_logger("frameflow.services.photos")

# Serializes the read-history / select / prepare / record sequence across all concurrent
# requests.  Without this, two threads can both read an empty history, both
# select the same photo, and both write to the shared sqlite3 connection
# simultaneously (which raises InterfaceError on Python 3.14+).
_rotation_lock = threading.Lock()


@dataclass(frozen=True)
class DisplayImage:
    """A photo chosen for display and the file to serve for it."""

    photo: Photo
    path: Path


class PhotoService:
    """Application service for photo display workflows."""

    def __init__(
        self,
        photo_repository: PhotoRepository,
        history_repository: RotationHistoryRepository,
        selection_service: PhotoSelectionService,
        display_images: DisplayImageCache | None = None,
        display_failures: DisplayFailures | None = None,
    ) -> None:
        self._photo_repository = photo_repository
        self._history_repository = history_repository
        self._selection_service = selection_service
        self._display_images = display_images
        self._display_failures = display_failures or DisplayFailures()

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
        recorded in the display failures and skipped. Returns None only if no photo can be
        served.
        """

        if self._display_images is None:
            raise RuntimeError("PhotoService was created without a display image cache.")
        return self._serve_next(
            library_id, client_id, self._display_images.get_or_create, skip_failed=True
        )

    def _serve_next(
        self,
        library_id: str,
        client_id: str,
        prepare: Callable[[Photo], Path],
        *,
        skip_failed: bool,
    ) -> DisplayImage | None:
        with _rotation_lock:
            photos = self._photo_repository.list_all(library_id)
            history = self._history_repository.recent_for_client(library_id, client_id)
            # Photos skipped for this request: missing files, photos with no original to
            # serve, and decode failures. Each pass removes one candidate.
            skipped_ids: set[str] = set()

            while True:
                candidates = [
                    photo
                    for photo in photos
                    if photo.id not in skipped_ids
                    and not (skip_failed and self._display_failures.contains(photo.id))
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

                try:
                    self._history_repository.record(
                        library_id,
                        DisplayEvent(
                            photo_id=selected.id,
                            client_id=client_id,
                            displayed_at=datetime.now(UTC),
                        ),
                    )
                except PhotoNotInLibraryError:
                    # The photo left the library after it was selected (for example, sync
                    # deleted its row). The file is already prepared, so serve it anyway.
                    _logger.warning(
                        "Photo left the library before its display was recorded;"
                        " history not written: photo_id=%s",
                        selected.id,
                    )
                return DisplayImage(photo=selected, path=path)


class _NoOriginalFileError(Exception):
    """Raised by _original_file for a photo that has no local original (a reference photo)."""


def _original_file(photo: Photo) -> Path:
    if photo.source_path is None:
        raise _NoOriginalFileError(photo.id)
    return photo.source_path
