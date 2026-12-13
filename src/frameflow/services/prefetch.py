"""Background prefetch of each display's next reference photo (ADR-0014, RM6b).

One worker thread runs the jobs, so a slow Apple call never takes a request thread. At most
one job per display is queued or running; the rest are dropped.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor

from frameflow.infrastructure.logging import get_logger

_logger = get_logger("frameflow.services.prefetch")


class Prefetcher:
    """Run prefetch jobs on one background thread, at most one in flight per display."""

    def __init__(self, executor: Executor | None = None) -> None:
        self._executor = executor
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._closed = False

    def submit(self, display_id: str, work: Callable[[], None]) -> bool:
        """Queue work for a display; False (dropped) if one is in flight or after close()."""

        with self._lock:
            if self._closed or display_id in self._in_flight:
                return False
            self._in_flight.add(display_id)
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="frameflow-prefetch"
                )
            executor = self._executor
        try:
            executor.submit(self._run, display_id, work)
        except RuntimeError:  # the executor was shut down after the check above
            self._finish(display_id)
            return False
        return True

    def close(self) -> None:
        """Drop later submits and cancel queued jobs, without waiting for one in flight."""

        with self._lock:
            self._closed = True
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _run(self, display_id: str, work: Callable[[], None]) -> None:
        try:
            work()
        except Exception:
            # The job logs its own outcome; this only keeps the worker alive. No details:
            # an exception message could hold a URL.
            _logger.debug("display prefetch outcome=error")
        finally:
            self._finish(display_id)

    def _finish(self, display_id: str) -> None:
        with self._lock:
            self._in_flight.discard(display_id)
