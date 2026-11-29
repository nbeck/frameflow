"""Photo orchestration service."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from frameflow.derivatives import DisplayFailures, DisplayImageCache, DisplayImageError
from frameflow.domain import DisplayEvent, Photo
from frameflow.history import RotationHistoryRepository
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

    def get_photo_by_id(self, photo_id: str) -> Photo | None:
        """Return a photo by its canonical ID."""
        return self._photo_repository.get_by_id(photo_id)

    def list_photos(self) -> list[Photo]:
        """Return all known photos."""
        return self._photo_repository.list_all()

    def get_next_photo(self, client_id: str) -> Photo | None:
        """Return and record the next photo for a client, to be served as its original file.

        Photos whose source file is missing are marked unavailable and skipped. Returns None
        only if no photo can be served.
        """

        served = self._serve_next(client_id, _original_file, skip_failed=False)
        return served.photo if served else None

    def get_next_display_image(self, client_id: str) -> DisplayImage | None:
        """Return and record the next photo for a display client, with its display JPEG.

        The JPEG exists on disk before the display event is recorded. Photos whose source
        file is missing are marked unavailable and skipped; photos that fail to decode are
        recorded in the display failures and skipped. Returns None only if no photo can be
        served.
        """

        if self._display_images is None:
            raise RuntimeError("PhotoService was created without a display image cache.")
        return self._serve_next(client_id, self._display_images.get_or_create, skip_failed=True)

    def _serve_next(
        self,
        client_id: str,
        prepare: Callable[[Photo], Path],
        *,
        skip_failed: bool,
    ) -> DisplayImage | None:
        with _rotation_lock:
            photos = self._photo_repository.list_all()
            history = self._history_repository.recent_for_client(client_id)
            # Skip sets for this request: missing files by path (the key mark_unavailable
            # uses), decode failures by photo ID. Each pass removes one candidate.
            skipped_paths: set[Path] = set()
            failed_ids: set[str] = set()

            while True:
                candidates = [
                    photo
                    for photo in photos
                    if photo.source_path not in skipped_paths
                    and photo.id not in failed_ids
                    and not (skip_failed and self._display_failures.contains(photo.id))
                ]
                selected = self._selection_service.next_photo(candidates, history)
                if selected is None:
                    return None

                if not selected.source_path.exists():
                    _logger.warning(
                        "Photo file missing, skipping: client_id=%s photo_id=%s path=%s",
                        client_id,
                        selected.id,
                        selected.source_path,
                    )
                    self._photo_repository.mark_unavailable({selected.source_path})
                    skipped_paths.add(selected.source_path)
                    continue

                try:
                    path = prepare(selected)
                except DisplayImageError as exc:
                    _logger.warning(
                        "Display image generation failed, skipping: client_id=%s photo_id=%s"
                        " path=%s error=%s",
                        client_id,
                        selected.id,
                        selected.source_path,
                        exc,
                    )
                    self._display_failures.record(selected, exc.error_type)
                    failed_ids.add(selected.id)
                    continue

                self._history_repository.record(
                    DisplayEvent(
                        photo_id=selected.id,
                        client_id=client_id,
                        displayed_at=datetime.now(UTC),
                    )
                )
                return DisplayImage(photo=selected, path=path)


def _original_file(photo: Photo) -> Path:
    return photo.source_path
