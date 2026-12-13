"""Sliding-hour Apple request budgets (ADR-0014, RM7a).

Every Apple request counts: the sync worker's listings and the display fetches and prefetches
alike. One window per library and one global. A library over its budget, or any library when
the global one is spent, is cache-only until the oldest requests leave the hour. Kept in memory:
a restart forgives a spent budget (the stored Apple pause and the worker's staggered first
polls bound what that allows). Holds counts and times only, never a link, token or URL.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

WINDOW_SECONDS = 3600.0
LIBRARY_SCOPE = "library"
GLOBAL_SCOPE = "global"


@dataclass(frozen=True)
class BudgetUsage:
    """Requests used in the last hour against the limits, for /status (RM7c)."""

    library_used: int
    library_limit: int
    global_used: int
    global_limit: int


class RequestBudget:
    """Count Apple requests in a sliding hour, per library and overall.

    A poll or fetch checks allows() before it starts; the provider calls record() for every
    request it makes. One operation can therefore overshoot a limit by its own request count
    (a full re-list is about thirty pages); the next check then holds everything.
    """

    def __init__(
        self,
        per_library: int,
        global_limit: int,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        window: float = WINDOW_SECONDS,
    ) -> None:
        if per_library < 1 or global_limit < 1:
            raise ValueError("request budgets must be at least 1")
        self._per_library = per_library
        self._global_limit = global_limit
        self._monotonic = monotonic
        self._window = window
        self._lock = threading.Lock()
        self._library: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()

    def record(self, library_id: str) -> None:
        """Count one Apple request for library_id."""

        now = self._monotonic()
        with self._lock:
            self._prune(now)
            self._library.setdefault(library_id, deque()).append(now)
            self._global.append(now)

    def allows(self, library_id: str) -> bool:
        """True if library_id may start a new Apple operation."""

        return self.exhausted(library_id) is None

    def exhausted(self, library_id: str) -> str | None:
        """Return "library" or "global" for the budget that is spent, else None.

        The library's own budget is reported first when both are spent.
        """

        with self._lock:
            self._prune(self._monotonic())
            if len(self._library.get(library_id, ())) >= self._per_library:
                return LIBRARY_SCOPE
            if len(self._global) >= self._global_limit:
                return GLOBAL_SCOPE
            return None

    def wait_seconds(self, library_id: str) -> float:
        """Seconds until library_id may start a new operation (0 when it may now)."""

        with self._lock:
            now = self._monotonic()
            self._prune(now)
            waits = [0.0]
            window = self._library.get(library_id, deque())
            if len(window) >= self._per_library:
                waits.append(self._expiry(window, self._per_library, now))
            if len(self._global) >= self._global_limit:
                waits.append(self._expiry(self._global, self._global_limit, now))
            return max(waits)

    def usage(self, library_id: str) -> BudgetUsage:
        with self._lock:
            self._prune(self._monotonic())
            return BudgetUsage(
                library_used=len(self._library.get(library_id, ())),
                library_limit=self._per_library,
                global_used=len(self._global),
                global_limit=self._global_limit,
            )

    def _expiry(self, window: deque[float], limit: int, now: float) -> float:
        # The window drops below the limit when its (len - limit)th oldest request expires.
        return max(0.0, window[len(window) - limit] + self._window - now)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._global and self._global[0] <= cutoff:
            self._global.popleft()
        for library_id in list(self._library):
            window = self._library[library_id]
            while window and window[0] <= cutoff:
                window.popleft()
            if not window:
                del self._library[library_id]
