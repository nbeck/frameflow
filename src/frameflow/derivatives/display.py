"""Display-safe JPEG derivatives.

Display JPEGs are generated files (ADR-0004): they are written under a separate generated-files
directory, never next to an original, and deleting them only costs the time to regenerate them.
Originals are opened for reading only.
"""

from __future__ import annotations

import io
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from frameflow.domain import Photo
from frameflow.metadata import register_image_formats

register_image_formats()

JPEG_QUALITY = 85

# Bump when the rendering recipe changes, so existing files are regenerated under a new folder.
RECIPE_VERSION = 1


class DisplayImageError(Exception):
    """Raised when an original cannot be decoded into a display JPEG."""

    def __init__(self, source_path: Path | None, cause: Exception) -> None:
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.source_path = source_path
        self.error_type = type(cause).__name__


class DisplayImageCache:
    """Generate and reuse display JPEGs, keyed by content hash and recipe."""

    def __init__(self, root: Path, max_edge: int) -> None:
        self._max_edge = max_edge
        self._directory = root / "display" / f"max{max_edge}-q{JPEG_QUALITY}-v{RECIPE_VERSION}"

    def path_for(self, photo: Photo) -> Path:
        """Return where the display JPEG for a photo is stored.

        Keyed by Photo.id, which is the content hash for filesystem photos.
        """

        return self._directory / photo.id[:2] / f"{photo.id}.jpg"

    def get_or_create(self, photo: Photo) -> Path:
        """Return the display JPEG for a photo, generating it if it is not cached.

        Raises DisplayImageError if the original cannot be decoded, or if the photo is a
        reference photo with no cached JPEG (fetching from the provider is not built yet).
        Raises OSError if the JPEG cannot be written; that is a server problem, not a
        problem with the photo.
        """

        target = self.path_for(photo)
        if target.is_file():
            return target

        source_path = photo.source_path
        if source_path is None:
            raise DisplayImageError(None, LookupError("no local original to render"))
        data = self._render(source_path)
        _write_atomically(target, data)
        return target

    def _render(self, source_path: Path) -> bytes:
        try:
            with Image.open(source_path) as image:
                if image.format == "JPEG":
                    # Let libjpeg decode at a reduced scale that still covers the target size.
                    image.draft(None, _draft_size(image.size, self._max_edge))
                # pillow-heif applies HEIC rotation when it opens the file and resets the EXIF
                # and XMP orientation tags to 1, so this cannot rotate a HEIC a second time.
                # JPEG, PNG and WebP are not rotated on open, so they need it.
                upright = ImageOps.exif_transpose(image)
            rgb = upright.convert("RGB")
            rgb.thumbnail((self._max_edge, self._max_edge))
            buffer = io.BytesIO()
            rgb.save(buffer, format="JPEG", quality=JPEG_QUALITY)
        except Exception as exc:
            # Pillow and its plugins raise several types for undecodable files (OSError,
            # ValueError, SyntaxError, UnidentifiedImageError), so all of them count.
            raise DisplayImageError(source_path, exc) from exc

        return buffer.getvalue()


def _draft_size(size: tuple[int, int], max_edge: int) -> tuple[int, int]:
    """Return the smallest size, in the original aspect ratio, that still reaches max_edge."""

    width, height = size
    longest = max(width, height)
    if longest <= max_edge:
        return size
    return (max(1, width * max_edge // longest), max(1, height * max_edge // longest))


def _write_atomically(target: Path, data: bytes) -> None:
    """Write data to target so that readers never see a partial file."""

    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class DisplayFailure:
    """A photo whose display JPEG could not be generated."""

    photo_id: str
    source_path: Path | None
    error: str


class DisplayFailures:
    """In-memory record of photos that failed to decode, keyed by photo ID.

    A recorded photo is skipped by the display endpoint until FrameFlow restarts. A repaired
    file has a new content hash, and so a new photo ID, and gets a fresh attempt.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, DisplayFailure] = {}

    def record(self, photo: Photo, error: str) -> None:
        """Record that a photo's display JPEG could not be generated."""

        with self._lock:
            self._failures[photo.id] = DisplayFailure(
                photo_id=photo.id, source_path=photo.source_path, error=error
            )

    def contains(self, photo_id: str) -> bool:
        """Return whether a photo has a recorded failure."""

        with self._lock:
            return photo_id in self._failures

    def snapshot(self) -> list[DisplayFailure]:
        """Return all recorded failures, ordered by source path, then photo ID."""

        with self._lock:
            failures = list(self._failures.values())
        return sorted(
            failures, key=lambda failure: (str(failure.source_path or ""), failure.photo_id)
        )
