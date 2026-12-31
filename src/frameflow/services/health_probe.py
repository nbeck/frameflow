"""Cached check that the database can take a write (#197)."""

import threading
import time
from collections.abc import Callable
from pathlib import Path

from frameflow.infrastructure.logging import get_logger
from frameflow.storage import write_probe_error

_logger = get_logger("frameflow.services.health")

# /health is public, so requests share one probe per this many seconds.
CACHE_SECONDS = 5.0
# The server's own connection counts as stuck once every write on it has failed for this long.
FAILING_SECONDS = 60.0
# ... and the latest failure is this recent. Two stray failures in a quiet night, with no write
# between them to succeed, are not an outage.
RECENT_FAILURE_SECONDS = 300.0


class HealthProbe:
    """Answers "can the server save changes?" from a check at most CACHE_SECONDS old.

    Two checks, because either connection can be stuck alone: a fresh connection takes the
    write lock, and the server's shared connection has not been failing every write for
    FAILING_SECONDS, most recently within RECENT_FAILURE_SECONDS. The second reads a record in
    memory and never touches that connection.
    """

    def __init__(
        self,
        database_path: Path,
        shared_failure_seconds: Callable[[], float],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = database_path
        self._shared_failure_seconds = shared_failure_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._checked_at: float | None = None
        self._writable = True

    def writable(self) -> bool:
        """Return whether the database takes writes. Logs only when the answer changes."""

        with self._lock:
            if self._checked_at is None or self._clock() - self._checked_at >= CACHE_SECONDS:
                error = write_probe_error(self._path) or self._shared_error()
                self._checked_at = self._clock()
                if error is not None and self._writable:
                    _logger.warning("Health: the database cannot save changes (%s)", error)
                elif error is None and not self._writable:
                    _logger.info("Health: the database can save changes again")
                self._writable = error is None
            return self._writable

    def _shared_error(self) -> str | None:
        seconds = self._shared_failure_seconds()
        if seconds < FAILING_SECONDS:
            return None
        return f"every write on the server's connection failed for {seconds:.0f}s"
