"""Rotation history repository."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from frameflow.domain import DisplayEvent
from frameflow.storage import write_transaction


class PhotoNotInLibraryError(ValueError):
    """Raised when a display event names a photo that is not in the given library."""


class RotationHistoryRepository:
    """Repository for recording and querying display history."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def record(self, library_id: str, event: DisplayEvent) -> None:
        """Record that a photo in a library was displayed by a client.

        Raises PhotoNotInLibraryError (a ValueError), and writes nothing, if the photo is
        not in the library: for example, sync deleted its row after it was selected.
        """

        with write_transaction(self._connection):
            cursor = self._connection.execute(
                """
                INSERT INTO photo_history (
                    photo_id,
                    client_name,
                    displayed_at
                )
                SELECT ?, ?, ?
                WHERE EXISTS (
                    SELECT 1 FROM photos WHERE photo_key = ? AND library_id = ?
                )
                """,
                (
                    event.photo_id,
                    event.client_id,
                    event.displayed_at.isoformat(),
                    event.photo_id,
                    library_id,
                ),
            )

        if cursor.rowcount == 0:
            raise PhotoNotInLibraryError(
                f"Photo is not in library {library_id!r}: photo_id={event.photo_id}"
            )

    def recent_for_client(
        self, library_id: str, client_id: str, limit: int = 100
    ) -> list[DisplayEvent]:
        """Return a client's recent display events for photos in one library.

        History has no library column: each row's photo_id is one photo, and a photo belongs
        to exactly one library, so the photo decides (ADR-0014 isolation).
        """

        rows = self._connection.execute(
            """
            SELECT photo_id, client_name, displayed_at
            FROM photo_history
            WHERE client_name = ?
            AND photo_id IN (SELECT photo_key FROM photos WHERE library_id = ?)
            ORDER BY displayed_at DESC
            LIMIT ?
            """,
            (client_id, library_id, limit),
        ).fetchall()

        return [
            DisplayEvent(
                photo_id=str(row[0]),
                client_id=str(row[1]),
                displayed_at=datetime.fromisoformat(str(row[2])),
            )
            for row in rows
        ]

    def last_displayed_for_client(self, library_id: str, client_id: str) -> list[DisplayEvent]:
        """Return one event per photo in a library: the client's latest display of it.

        Reads the client's whole history for the library, so every photo it has shown
        counts as shown however long ago (#163). Ordered newest first. Served by the
        (client_name, photo_id, displayed_at) index without reading the table.
        """

        rows = self._connection.execute(
            """
            SELECT photo_id, client_name, MAX(displayed_at) AS last_displayed_at
            FROM photo_history
            WHERE client_name = ?
            AND photo_id IN (SELECT photo_key FROM photos WHERE library_id = ?)
            GROUP BY photo_id
            ORDER BY last_displayed_at DESC, photo_id
            """,
            (client_id, library_id),
        ).fetchall()

        return [
            DisplayEvent(
                photo_id=str(row[0]),
                client_id=str(row[1]),
                displayed_at=datetime.fromisoformat(str(row[2])),
            )
            for row in rows
        ]

    def last_seen_by_client(self) -> dict[str, datetime]:
        """Return each client's latest display time, across every library (admin page).

        A client with no history is absent. Served by the (client_name, ...) index.
        """

        rows = self._connection.execute(
            "SELECT client_name, MAX(displayed_at) FROM photo_history GROUP BY client_name"
        ).fetchall()
        return {str(row[0]): datetime.fromisoformat(str(row[1])) for row in rows}

    def served_between(self, start: datetime, end: datetime) -> set[str]:
        """Return the clients served a photo from `start` to `end`, both included.

        Compared as UTC ISO strings, as in count_since. Served by the displayed_at index.
        """

        rows = self._connection.execute(
            "SELECT DISTINCT client_name FROM photo_history WHERE displayed_at BETWEEN ? AND ?",
            (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat()),
        ).fetchall()
        return {str(row[0]) for row in rows}

    def count_since(self, client_name: str, since: datetime) -> int:
        """Return how many photos a client was served at or after `since`, in any library.

        Stored times are UTC ISO strings (PhotoService), so `since` is compared in UTC.
        """

        row = self._connection.execute(
            "SELECT COUNT(*) FROM photo_history WHERE client_name = ? AND displayed_at >= ?",
            (client_name, since.astimezone(UTC).isoformat()),
        ).fetchone()
        return int(row[0])

    def count(self) -> int:
        """Return the number of stored display events."""

        row = self._connection.execute("SELECT COUNT(*) FROM photo_history").fetchone()

        assert row is not None

        return int(row[0])
