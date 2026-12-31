"""Background scan scheduler."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from frameflow.scanning.scanner import PhotoScanner
from frameflow.services import SkippedFile


class SyncAlreadyRunningError(Exception):
    """Raised when a sync is requested while one is already in progress."""


@dataclass
class SyncState:
    """In-memory record of the most recent sync run."""

    last_sync_completed_at: datetime | None = None
    last_sync_photos_processed: int | None = None
    last_sync_photos_skipped: int | None = None
    last_sync_skipped_files: list[SkippedFile] = field(default_factory=list)
    sync_running: bool = False


class ScanScheduler:
    """Trigger background scans."""

    def __init__(
        self,
        scanner: PhotoScanner,
        sync_state: SyncState | None = None,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        """on_failure runs after a scan that raised, before the error reaches the caller."""

        self._scanner = scanner
        self._on_failure = on_failure
        self._state = sync_state or SyncState()
        self._lock = threading.Lock()

    def run_once(self) -> int:
        """Run a single scan immediately.

        Raises SyncAlreadyRunningError if a sync is already in progress.
        """

        if not self._lock.acquire(blocking=False):
            raise SyncAlreadyRunningError("Sync already in progress.")
        try:
            self._state.sync_running = True
            result = self._scanner.scan()
        except BaseException:
            if self._on_failure is not None:
                self._on_failure()
            raise
        finally:
            self._state.sync_running = False
            self._lock.release()

        self._state.last_sync_completed_at = datetime.now(UTC)
        self._state.last_sync_photos_processed = result.processed
        self._state.last_sync_photos_skipped = result.skipped_count
        self._state.last_sync_skipped_files = result.skipped_files
        return result.processed
