"""The last photo served to each display, kept for a short repeat window (#177).

Some display clients (DAKboard) ask for a photo twice per refresh, a second or two apart.
Serving the same photo to the second request keeps history to what the screen showed and
halves provider fetches. In memory only: a restart forgets the window.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RecentServe:
    """A photo served to a display within the window."""

    photo_id: str
    path: Path
    age_seconds: float


class DisplayRepeatWindow:
    """Remember each display's last served photo for `seconds` (0 turns it off).

    Callers hold the rotation lock around remember and recent.
    """

    def __init__(self, seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._seconds = seconds
        self._clock = clock
        self._served: dict[tuple[str, str], tuple[str, Path, float]] = {}

    def remember(self, library_id: str, client_id: str, photo_id: str, path: Path) -> None:
        """Record that this photo's JPEG was just served to the display."""

        if self._seconds > 0:
            self._served[(library_id, client_id)] = (photo_id, path, self._clock())

    def recent(self, library_id: str, client_id: str) -> RecentServe | None:
        """The display's last serve in this library, if it is inside the window."""

        entry = self._served.get((library_id, client_id))
        if entry is None or self._seconds <= 0:
            return None
        photo_id, path, served_at = entry
        age = self._clock() - served_at
        if age >= self._seconds:
            return None
        return RecentServe(photo_id=photo_id, path=path, age_seconds=age)
