"""Display-safe JPEG derivatives.

Display JPEGs are generated files (ADR-0004): they are written under a separate generated-files
directory, never next to an original, and deleting them only costs the time to regenerate them.
Originals are opened for reading only.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from frameflow.domain import Photo, split_photo_id
from frameflow.infrastructure.logging import get_logger
from frameflow.metadata import register_image_formats
from frameflow.storage.schema import DEFAULT_LIBRARY_ID

register_image_formats()

JPEG_QUALITY = 85

# Bump when the rendering recipe changes, so existing files are regenerated under a new folder.
RECIPE_VERSION = 1

_logger = get_logger("frameflow.derivatives.display")

# Before RM2b, display JPEGs sat directly under the recipe folder: <xx>/<64 hex>.jpg.
_LEGACY_SHARD = re.compile(r"[0-9a-f]{2}")
_LEGACY_FILE = re.compile(r"[0-9a-f]{64}\.jpg")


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

        The path is <library_id>/<shard>/<Photo.id>.jpg under the recipe folder. The shard is
        the first two characters of the ID's hash part, so a local photo keeps its old shard
        (id[:2]) and a reference photo "ck-3f9a..." goes under "3f".
        """

        _, body = split_photo_id(photo.id)
        return self._directory / photo.library_id / body[:2] / f"{photo.id}.jpg"

    def move_legacy_files(self) -> int:
        """Move pre-library display JPEGs into the default library's folder; return the count.

        Only <xx>/<64 hex>.jpg files directly under the current recipe folder are moved, where
        xx is the file's first two characters. Each goes to default/<xx>/ by rename, and each
        shard folder left empty is removed. Anything else is left alone: temporary files,
        other recipes and library folders. A file that cannot be moved stays where it is; its
        photo is re-rendered on its next display. This never raises.
        """

        moved = 0
        failed = 0
        try:
            shards = [
                entry
                for entry in self._directory.iterdir()
                if _LEGACY_SHARD.fullmatch(entry.name) and entry.is_dir()
            ]
        except OSError:
            shards = []
        for shard in shards:
            moved_here = 0
            try:
                files = [
                    entry
                    for entry in shard.iterdir()
                    if _LEGACY_FILE.fullmatch(entry.name)
                    and entry.name[:2] == shard.name
                    and entry.is_file()
                ]
            except OSError:
                failed += 1
                continue
            for file in files:
                target = self._directory / DEFAULT_LIBRARY_ID / shard.name / file.name
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(file, target)
                except OSError:
                    failed += 1
                    continue
                moved += 1
                moved_here += 1
            if moved_here:
                # Fails if not empty: a file that failed to move, or one that did not match.
                with contextlib.suppress(OSError):
                    shard.rmdir()
        if failed:
            _logger.warning(
                "Display cache move left files in the old layout; they will be re-rendered:"
                " moved=%d failed=%d",
                moved,
                failed,
            )
        else:
            _logger.debug("Display cache move: moved=%d", moved)
        return moved

    def get_or_create(self, photo: Photo) -> Path:
        """Return the display JPEG for a photo, generating it if it is not cached.

        Raises DisplayImageError if the original cannot be decoded, or if the photo is a
        reference photo with no cached JPEG (fetching it is the ReferenceFetcher's job).
        Raises OSError if the JPEG cannot be written; that is a server problem, not a
        problem with the photo.
        """

        target = self.cached(photo)
        if target is not None:
            return target

        source_path = photo.source_path
        if source_path is None:
            raise DisplayImageError(None, LookupError("no local original to render"))
        return self.store(photo, self._render(source_path))

    def cached(self, photo: Photo) -> Path | None:
        """Return the photo's display JPEG if it is already on disk, without rendering."""

        target = self.path_for(photo)
        return target if target.is_file() else None

    def store(self, photo: Photo, jpeg: bytes) -> Path:
        """Write a rendered display JPEG for a photo atomically and return its path.

        Two writers of the same photo each write a temporary file and rename it into place,
        so readers only ever see one complete file.
        """

        target = self.path_for(photo)
        _write_atomically(target, jpeg)
        return target

    def render_bytes(self, data: bytes) -> bytes:
        """Render an image held in memory (a provider rendition) into a display JPEG.

        Same recipe as a local original. Raises DisplayImageError if the bytes cannot be
        decoded. The result holds no EXIF, GPS or XMP.
        """

        try:
            with Image.open(io.BytesIO(data)) as image:
                return self._encode(image)
        except Exception as exc:
            raise DisplayImageError(None, exc) from exc

    def _render(self, source_path: Path) -> bytes:
        try:
            with Image.open(source_path) as image:
                return self._encode(image)
        except Exception as exc:
            # Pillow and its plugins raise several types for undecodable files (OSError,
            # ValueError, SyntaxError, UnidentifiedImageError), so all of them count.
            raise DisplayImageError(source_path, exc) from exc

    def _encode(self, image: Image.Image) -> bytes:
        """The one render recipe: upright, RGB, fit within max_edge, JPEG q85, no metadata.

        Pillow writes no EXIF, ICC or XMP to a JPEG unless they are passed to save(), so the
        source's GPS and camera tags never reach the display file.
        """

        if image.format == "JPEG":
            # Let libjpeg decode at a reduced scale that still covers the target size.
            image.draft(None, _draft_size(image.size, self._max_edge))
        # pillow-heif applies HEIC rotation when it opens the file and resets the EXIF and XMP
        # orientation tags to 1, so this cannot rotate a HEIC a second time. JPEG, PNG and
        # WebP are not rotated on open, so they need it.
        upright = ImageOps.exif_transpose(image)
        rgb = upright.convert("RGB")
        rgb.thumbnail((self._max_edge, self._max_edge))
        buffer = io.BytesIO()
        rgb.save(buffer, format="JPEG", quality=JPEG_QUALITY)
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
