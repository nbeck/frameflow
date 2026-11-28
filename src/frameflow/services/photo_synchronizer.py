"""Photo synchronization service."""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from frameflow.infrastructure.logging import get_logger
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate
from frameflow.storage import PhotoRepository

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
    ) -> None:
        self._repository = repository
        self._extractor = extractor

    def sync(self, candidates: Iterable[FileCandidate]) -> SyncResult:
        """Synchronize all discovered photo candidates.

        Files that cannot be read or identified are skipped and do not affect the
        remaining sync. The result counts every skipped file and keeps the most
        recent MAX_SKIPPED_FILES_REPORTED of them.
        """
        processed = 0
        skipped_count = 0
        skipped_files: deque[SkippedFile] = deque(maxlen=MAX_SKIPPED_FILES_REPORTED)
        current_paths: set[Path] = set()

        for candidate in candidates:
            current_paths.add(candidate.path)
            try:
                photo = self._extractor.extract(candidate)
                self._repository.upsert(photo)
                processed += 1
            except OSError as exc:
                skipped_count += 1
                skipped_files.append(
                    SkippedFile(source_path=candidate.path, error=type(exc).__name__)
                )
                _logger.warning(
                    "Skipping file during sync: %s",
                    candidate.path,
                    exc_info=True,
                )

        missing_paths = set(self._repository.list_paths()) - current_paths
        self._repository.mark_unavailable(missing_paths)
        if missing_paths:
            _logger.warning("Marked %d photo(s) as unavailable", len(missing_paths))

        return SyncResult(
            processed=processed,
            skipped_count=skipped_count,
            skipped_files=list(skipped_files),
        )
