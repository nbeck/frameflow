"""Display repository: reference-library displays and their token digests (ADR-0014).

Only the SHA-256 hex digest of a display token is stored; this module never sees a token.
Displays of the default library are configured in FRAMEFLOW_DISPLAY_TOKENS, not here.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from .schema import DEFAULT_LIBRARY_ID


class DisplayExistsError(Exception):
    """Raised when a display is added with an ID that is already stored."""

    def __init__(self, display_id: str) -> None:
        super().__init__(f"Display already exists: {display_id}")
        self.display_id = display_id


class NoSuchLibraryError(LookupError):
    """Raised when a display is added for a library that is not stored (or is default)."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"No such reference library: {library_id}")
        self.library_id = library_id


@dataclass(frozen=True)
class DisplayRow:
    """One stored display. The digest is left out of repr so it never reaches a log."""

    display_id: str
    library_id: str
    token_sha256: str = field(repr=False)
    created_at: str = ""


class DisplayRepository:
    """Repository for the displays table."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, display_id: str) -> DisplayRow | None:
        """Return the display with this ID, or None. One primary-key lookup."""

        row = self._connection.execute(
            "SELECT display_id, library_id, token_sha256, created_at "
            "FROM displays WHERE display_id = ?",
            (display_id,),
        ).fetchone()
        return None if row is None else _to_row(row)

    def list(self) -> list[DisplayRow]:
        """Return every stored display, ordered by ID."""

        rows = self._connection.execute(
            "SELECT display_id, library_id, token_sha256, created_at "
            "FROM displays ORDER BY display_id"
        ).fetchall()
        return [_to_row(row) for row in rows]

    def list_ids(self) -> set[str]:
        """Return every stored display ID."""

        rows = self._connection.execute("SELECT display_id FROM displays").fetchall()
        return {str(row[0]) for row in rows}

    def add(self, display_id: str, library_id: str, token_sha256: str) -> None:
        """Store a display for a reference library, in one BEGIN IMMEDIATE transaction.

        Raises NoSuchLibraryError if the library is not stored or is the default library,
        and DisplayExistsError if the display ID is taken. Nothing is written in either case.
        """

        if library_id == DEFAULT_LIBRARY_ID:
            raise NoSuchLibraryError(library_id)
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            exists = self._connection.execute(
                "SELECT 1 FROM libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if exists is None:
                raise NoSuchLibraryError(library_id)
            self._connection.execute(
                "INSERT INTO displays (display_id, library_id, token_sha256) VALUES (?, ?, ?)",
                (display_id, library_id, token_sha256),
            )
        except sqlite3.IntegrityError as exc:
            self._connection.rollback()
            if "displays.display_id" in str(exc):
                raise DisplayExistsError(display_id) from None
            # A token_sha256 collision needs a SHA-256 collision; never echo the value.
            raise sqlite3.IntegrityError("display could not be stored") from None
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()

    def remove(self, display_id: str) -> bool:
        """Delete a display. Returns False if there was no such display."""

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._connection.execute(
                "DELETE FROM displays WHERE display_id = ?", (display_id,)
            )
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return cursor.rowcount > 0


def _to_row(row: tuple[object, ...]) -> DisplayRow:
    return DisplayRow(
        display_id=str(row[0]),
        library_id=str(row[1]),
        token_sha256=str(row[2]),
        created_at=str(row[3]),
    )
