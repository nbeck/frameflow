"""The stored Apple pause: one row in apple_pause (ADR-0014, RM7a).

Every call opens its own short-lived connection, so the sync worker, the request threads and
the prefetch thread can all write it without sharing a connection. Reads and writes carry a
UTC wall-clock time and a short reason code, never provider text.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .database import BUSY_TIMEOUT_SECONDS

# One fixed-width UTC format, so a later pause also sorts later as text.
_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


class ApplePauseStore:
    """Load and extend the single apple_pause row of one database file."""

    def __init__(self, database_path: Path, timeout: float = BUSY_TIMEOUT_SECONDS) -> None:
        self._path = database_path
        self._timeout = timeout

    def load(self) -> tuple[datetime, str] | None:
        """Return (paused_until, reason) as stored, or None when there is no row."""

        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT paused_until, reason FROM apple_pause WHERE id = 1"
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        return datetime.strptime(str(row[0]), _FORMAT).replace(tzinfo=UTC), str(row[1])

    def extend(self, until: datetime, reason: str) -> None:
        """Store the pause end if it is later than the stored one (never shortens a pause)."""

        text = until.astimezone(UTC).strftime(_FORMAT)
        connection = self._connect()
        try:
            with connection:
                connection.execute(
                    """
                    INSERT INTO apple_pause (id, paused_until, reason, updated_at)
                    VALUES (1, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(id) DO UPDATE SET
                        paused_until = excluded.paused_until,
                        reason = excluded.reason,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE excluded.paused_until > apple_pause.paused_until
                    """,
                    (text, reason),
                )
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=self._timeout)
