"""Library repository (ADR-0014)."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from frameflow.domain import Library

from .schema import DEFAULT_LIBRARY_ID

_COLUMNS = """
    id,
    name,
    provider,
    status,
    status_detail,
    link_token_enc,
    provider_state,
    throttled_until,
    last_synced_at,
    created_at,
    updated_at
"""


class LibraryExistsError(Exception):
    """Raised when a library is added with an ID that is already stored."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"Library already exists: {library_id}")
        self.library_id = library_id


class LibraryRepository:
    """Repository for storing and retrieving libraries."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, library_id: str) -> Library | None:
        """Return the library with this ID, or None."""

        query = f"SELECT {_COLUMNS} FROM libraries WHERE id = ?"  # noqa: S608 (constant columns)
        row = self._connection.execute(query, (library_id,)).fetchone()
        return None if row is None else _to_library(row)

    def list(self) -> list[Library]:
        """Return every library, ordered by ID."""

        query = f"SELECT {_COLUMNS} FROM libraries ORDER BY id"  # noqa: S608 (constant columns)
        rows = self._connection.execute(query)
        return [_to_library(row) for row in rows.fetchall()]

    def add(self, library: Library) -> None:
        """Store a new library. created_at and updated_at are set by the database.

        Raises LibraryExistsError if a library with this ID is already stored. Nothing is
        written in that case.
        """

        try:
            self._connection.execute(
                """
                INSERT INTO libraries (
                    id,
                    name,
                    provider,
                    status,
                    status_detail,
                    link_token_enc,
                    provider_state,
                    throttled_until,
                    last_synced_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    library.id,
                    library.name,
                    library.provider,
                    library.status,
                    library.status_detail,
                    library.link_token_enc,
                    library.provider_state,
                    _format(library.throttled_until),
                    _format(library.last_synced_at),
                ),
            )
        except sqlite3.IntegrityError as exc:
            self._connection.rollback()
            if "libraries.id" in str(exc):
                raise LibraryExistsError(library.id) from exc
            raise

        self._connection.commit()

    def delete(self, library_id: str) -> bool:
        """Delete a library and, by cascade, its displays. Returns False if it did not exist.

        The default (local) library cannot be deleted. Photos, history and cache files are
        not touched here; removing a family is the operator command's job (ADR-0014).
        """

        if library_id == DEFAULT_LIBRARY_ID:
            raise ValueError("The default library cannot be deleted")

        cursor = self._connection.execute("DELETE FROM libraries WHERE id = ?", (library_id,))
        self._connection.commit()
        return cursor.rowcount > 0


def _format(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse(value: object) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def _to_library(row: tuple[object, ...]) -> Library:
    return Library(
        id=str(row[0]),
        name=str(row[1]),
        provider=str(row[2]),
        status=str(row[3]),
        status_detail=None if row[4] is None else str(row[4]),
        link_token_enc=None if row[5] is None else str(row[5]),
        provider_state=None if row[6] is None else str(row[6]),
        throttled_until=_parse(row[7]),
        last_synced_at=_parse(row[8]),
        created_at=_parse(row[9]),
        updated_at=_parse(row[10]),
    )
