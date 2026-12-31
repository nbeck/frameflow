"""Photo synchronization service."""

from collections import deque
from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from frameflow.infrastructure.logging import get_logger
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate
from frameflow.storage import PhotoConflictError, PhotoRepository

_logger = get_logger("frameflow.scanning.synchronizer")

MAX_SKIPPED_FILES_REPORTED = 10


@dataclass(frozen=True)
class SkippedFile:
    """A discovered file that could not be synchronized."""

    source_path: Path
    error: str


@dataclass(frozen=True)
class SyncResult:
    """Outcome of a single synchronization run."""

    processed: int
    skipped_count: int = 0
    skipped_files: list[SkippedFile] = field(default_factory=list)


class PhotoSynchronizer:
    """Synchronize discovered files into the photo repository."""

    def __init__(
        self,
        repository: PhotoRepository,
        extractor: MetadataExtractor,
        library_id: str,
        write_lock: AbstractContextManager[object] | None = None,
    ) -> None:
        """write_lock is held for each write, never for the whole scan. Pass the server's
        write_lock when the repository uses its shared connection (#197)."""

        self._write_lock = write_lock if write_lock is not None else nullcontext()
        self._repository = repository
        self._extractor = extractor
        self._library_id = library_id

    def sync(self, candidates: Iterable[FileCandidate]) -> SyncResult:
        """Synchronize all discovered photo candidates.

        Candidates are processed in winner order (see duplicate_sort_key), whatever order
        the provider discovered them in. When several files hold the same content, the
        first one keeps the photo and the others are skipped as DuplicateContent.

        Files that cannot be read or identified, or that conflict with a stored photo, are
        skipped and do not affect the remaining sync. Database failures that are not tied
        to one file still raise. The result counts every skipped file and keeps the most
        recent MAX_SKIPPED_FILES_REPORTED of them.
        """
        processed = 0
        skipped_count = 0
        skipped_files: deque[SkippedFile] = deque(maxlen=MAX_SKIPPED_FILES_REPORTED)
        current_paths: set[Path] = set()
        # Photo ID (the content hash for filesystem photos) -> the path that keeps it.
        winners: dict[str, Path] = {}

        for candidate in sorted(candidates, key=lambda c: duplicate_sort_key(c.path)):
            current_paths.add(candidate.path)
            try:
                photo = self._extractor.extract(candidate)
                winner = winners.get(photo.id)
                if winner is not None:
                    # Not a current path: a row stored here for older content must be
                    # marked unavailable, not served with this file's bytes.
                    current_paths.discard(candidate.path)
                    skipped_count += 1
                    skipped_files.append(
                        SkippedFile(
                            source_path=candidate.path,
                            error=f"DuplicateContent: same content as {winner}",
                        )
                    )
                    _logger.warning(
                        "Skipping duplicate file during sync: %s (same content as %s)",
                        candidate.path,
                        winner,
                    )
                    continue
                winners[photo.id] = candidate.path
                with self._write_lock:
                    self._repository.upsert(photo)
                processed += 1
            except (OSError, PhotoConflictError) as exc:
                skipped_count += 1
                skipped_files.append(
                    SkippedFile(source_path=candidate.path, error=type(exc).__name__)
                )
                _logger.warning(
                    "Skipping file during sync: %s",
                    candidate.path,
                    exc_info=True,
                )

        missing_paths = self._repository.list_paths(self._library_id) - current_paths
        # Only rows that change from available count, so a file still missing is quiet (#168).
        with self._write_lock:
            marked = self._repository.mark_unavailable(self._library_id, missing_paths)
        if marked:
            _logger.warning("Marked %d photo(s) as unavailable", marked)

        return SyncResult(
            processed=processed,
            skipped_count=skipped_count,
            skipped_files=list(skipped_files),
        )


def duplicate_sort_key(path: Path) -> tuple[int, str]:
    """Return the sort key that decides which of several identical files keeps the photo.

    Shortest path first, then lexicographic, so "IMG_0412.jpg" wins over
    "IMG_0412 copy.jpg". The key depends only on the path, not on discovery order.
    """

    text = str(path)
    return (len(text), text)
