"""Library repository (ADR-0014)."""

from __future__ import annotations

import builtins
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from frameflow.domain import Library

from .displays import DisplayChangedError, DisplayExistsError
from .photos import AVAILABLE_RULE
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


class _Unguarded:
    """Marker type: set_status was called without a link guard."""


_UNGUARDED = _Unguarded()


class LinkChangedError(Exception):
    """A stored link changed (or vanished) while it was being replaced."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"library '{library_id}' changed during the update; nothing was written")
        self.library_id = library_id


class LibraryExistsError(Exception):
    """Raised when a library is added with an ID that is already stored."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"Library already exists: {library_id}")
        self.library_id = library_id


class LibraryLimitError(Exception):
    """Raised when adding a reference library would go past FRAMEFLOW_MAX_REFERENCE_LIBRARIES."""

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(
            f"reference library limit reached ({count} of {limit}); "
            "raise FRAMEFLOW_MAX_REFERENCE_LIBRARIES to add more"
        )
        self.count = count
        self.limit = limit


@dataclass(frozen=True)
class RemovalCounts:
    """Rows deleted by LibraryRepository.remove_with_data."""

    photos: int
    history: int
    displays: int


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

    def count_reference(self) -> int:
        """Return how many reference libraries (provider other than local) are stored."""

        row = self._connection.execute(
            "SELECT COUNT(*) FROM libraries WHERE provider != 'local'"
        ).fetchone()
        return int(row[0])

    def photo_counts(self) -> dict[str, int]:
        """Return the number of photo rows per library ID (libraries with none are absent)."""

        rows = self._connection.execute(
            "SELECT library_id, COUNT(*) FROM photos GROUP BY library_id"
        ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def available_photo_counts(self) -> dict[str, int]:
        """Return the number of photos a display can show, per library ID (ADR-0013 read rule).

        This is what /status counts. Libraries with none are absent.
        """

        query = (
            f"SELECT library_id, COUNT(*) FROM photos WHERE {AVAILABLE_RULE} "  # noqa: S608
            "GROUP BY library_id"
        )
        rows = self._connection.execute(query).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def display_count(self, library_id: str) -> int:
        """Return how many displays show this library."""

        row = self._connection.execute(
            "SELECT COUNT(*) FROM displays WHERE library_id = ?", (library_id,)
        ).fetchone()
        return int(row[0])

    def add_reference(self, library: Library, limit: int) -> None:
        """Store a new reference library unless `limit` reference libraries already exist.

        The count and the insert run in one BEGIN IMMEDIATE transaction, so two concurrent
        adds cannot both pass the cap. Raises LibraryLimitError or LibraryExistsError; nothing
        is written in either case.
        """

        if library.provider == "local":
            raise ValueError("add_reference stores reference libraries only")
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            count = self.count_reference()
            if count >= limit:
                raise LibraryLimitError(count, limit)
            self._connection.execute(
                """
                INSERT INTO libraries (id, name, provider, link_token_enc)
                VALUES (?, ?, ?, ?)
                """,
                (library.id, library.name, library.provider, library.link_token_enc),
            )
        except sqlite3.IntegrityError as exc:
            self._connection.rollback()
            if "libraries.id" in str(exc):
                raise LibraryExistsError(library.id) from exc
            raise
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()

    def add_reference_with_display(
        self,
        library: Library,
        limit: int,
        display_id: str,
        token_sha256: str,
        token_ciphertext: str,
    ) -> None:
        """Store a new reference library and its first display in one transaction (AD3a).

        One BEGIN IMMEDIATE: the cap count, the library insert and the display insert. Raises
        LibraryLimitError, LibraryExistsError or DisplayExistsError; any failure rolls both
        inserts back, so a library is never stored without its display or the reverse.
        """

        if library.provider == "local":
            raise ValueError("add_reference_with_display stores reference libraries only")
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            count = self.count_reference()
            if count >= limit:
                raise LibraryLimitError(count, limit)
            try:
                self._connection.execute(
                    "INSERT INTO libraries (id, name, provider, link_token_enc)"
                    " VALUES (?, ?, ?, ?)",
                    (library.id, library.name, library.provider, library.link_token_enc),
                )
            except sqlite3.IntegrityError as exc:
                if "libraries.id" in str(exc):
                    raise LibraryExistsError(library.id) from None
                raise
            try:
                self._connection.execute(
                    "INSERT INTO displays (display_id, library_id, token_sha256, token_ciphertext)"
                    " VALUES (?, ?, ?, ?)",
                    (display_id, library.id, token_sha256, token_ciphertext),
                )
            except sqlite3.IntegrityError as exc:
                if "displays.display_id" in str(exc):
                    raise DisplayExistsError(display_id) from None
                # A token_sha256 collision needs a SHA-256 collision; never echo the value.
                raise sqlite3.IntegrityError("display could not be stored") from None
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()

    def set_link(self, library_id: str, link_token_enc: str) -> bool:
        """Replace a reference library's stored link. Returns False if there is no such row.

        A new link means a new album: provider_state, status, status_detail, throttled_until
        and last_synced_at are reset, so the next sync relists it.
        """

        cursor = self._connection.execute(
            """
            UPDATE libraries
            SET link_token_enc = ?,
                provider_state = NULL,
                status = 'ok',
                status_detail = NULL,
                throttled_until = NULL,
                last_synced_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND provider != 'local'
            """,
            (link_token_enc, library_id),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    def replace_links(
        self,
        changes: dict[str, tuple[str, str]],
        display_changes: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        """Swap stored links and display URLs in one BEGIN IMMEDIATE transaction (key rotation).

        changes maps a library ID to (expected current blob, new blob); display_changes maps a
        display ID to (expected current token_ciphertext, new one). If any row is missing or
        no longer holds its expected blob, nothing is written in either table and
        LinkChangedError or DisplayChangedError is raised. Only link_token_enc and
        token_ciphertext change: status, state, sync times and token digests are untouched.
        """

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            for library_id, (expected, replacement) in changes.items():
                cursor = self._connection.execute(
                    "UPDATE libraries SET link_token_enc = ? WHERE id = ? AND provider != 'local'"
                    " AND link_token_enc IS ?",
                    (replacement, library_id, expected),
                )
                if cursor.rowcount != 1:
                    raise LinkChangedError(library_id)
            for display_id, (expected, replacement) in (display_changes or {}).items():
                cursor = self._connection.execute(
                    "UPDATE displays SET token_ciphertext = ? WHERE display_id = ?"
                    " AND token_ciphertext IS ?",
                    (replacement, display_id, expected),
                )
                if cursor.rowcount != 1:
                    raise DisplayChangedError(display_id)
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()

    def reference_libraries(self) -> builtins.list[Library]:
        """Return every reference library (provider != 'local'), ordered by ID."""

        query = (
            f"SELECT {_COLUMNS} FROM libraries"  # noqa: S608 (constant columns)
            " WHERE provider != 'local' ORDER BY id"
        )
        return [_to_library(row) for row in self._connection.execute(query).fetchall()]

    def set_status(
        self,
        library_id: str,
        status: str,
        detail: str | None = None,
        throttled_until: datetime | None = None,
        *,
        expected_link_token_enc: str | _Unguarded | None = _UNGUARDED,
    ) -> bool:
        """Record a sync outcome that wrote no photos. Returns False if nothing was written.

        status is "ok", "degraded", "revoked" or "throttled"; detail is a short code such as
        "anomaly", never provider text. A successful sync sets status through
        PhotoRepository.apply_reference_changes instead.

        A poll passes the link it started with as expected_link_token_enc: if `library
        set-link` replaced the link meanwhile, the row no longer matches and nothing is
        written, so a stale poll cannot mark the new link revoked or throttled. False then
        means no such row or a changed link; get() tells them apart.
        """

        query = """
            UPDATE libraries
            SET status = ?,
                status_detail = ?,
                throttled_until = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """
        params: list[object] = [status, detail, _format(throttled_until), library_id]
        if not isinstance(expected_link_token_enc, _Unguarded):
            query += " AND link_token_enc IS ?"  # IS: a NULL link matches a NULL link
            params.append(expected_link_token_enc)
        cursor = self._connection.execute(query, params)
        self._connection.commit()
        return cursor.rowcount > 0

    def accept_sync(self, library_id: str) -> bool:
        """Let the next sync apply a held anomaly (ADR-0013, "Accepted risk").

        Returns True only if the library was held (status_detail 'anomaly'). The flag is
        one-shot: the next successful apply clears status_detail.
        """

        cursor = self._connection.execute(
            """
            UPDATE libraries
            SET status_detail = 'anomaly-accepted',
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status_detail = 'anomaly'
            """,
            (library_id,),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    def remove_with_data(self, library_id: str) -> RemovalCounts | None:
        """Delete a library with its photos, their history and its displays, in one transaction.

        Returns the counts, or None if the library does not exist. Any failure rolls the
        whole transaction back. The default (local) library cannot be removed. Cache files
        are not touched here; the operator command removes them after the commit (ADR-0014).
        """

        if library_id == DEFAULT_LIBRARY_ID:
            raise ValueError("The default library cannot be removed")

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            exists = self._connection.execute(
                "SELECT 1 FROM libraries WHERE id = ?", (library_id,)
            ).fetchone()
            if exists is None:
                self._connection.rollback()
                return None
            history = self._connection.execute(
                """
                DELETE FROM photo_history
                WHERE photo_id IN (SELECT content_hash FROM photos WHERE library_id = ?)
                """,
                (library_id,),
            ).rowcount
            photos = self._connection.execute(
                "DELETE FROM photos WHERE library_id = ?", (library_id,)
            ).rowcount
            displays = self._connection.execute(
                "DELETE FROM displays WHERE library_id = ?", (library_id,)
            ).rowcount
            self._connection.execute("DELETE FROM libraries WHERE id = ?", (library_id,))
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return RemovalCounts(photos=photos, history=history, displays=displays)

    def purge_revoked(self, library_id: str, link_token_enc: str | None) -> RemovalCounts | None:
        """Delete a revoked reference library's photos and their history, keep the library.

        One transaction. The library row, its encrypted link and its displays stay; status
        becomes "revoked" (detail "link_revoked") and provider_state is cleared. Returns the
        counts, or None (nothing written) if there is no such reference library or `library
        set-link` replaced the link since link_token_enc was read, so a stale poll cannot
        purge a library whose link was just fixed. Cache files are not touched here; the
        caller removes them after the commit (ADR-0014).
        """

        if library_id == DEFAULT_LIBRARY_ID:
            raise ValueError("The default library cannot be purged")

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            matched = self._connection.execute(
                "SELECT 1 FROM libraries WHERE id = ? AND provider != 'local'"
                " AND link_token_enc IS ?",
                (library_id, link_token_enc),
            ).fetchone()
            if matched is None:
                self._connection.rollback()
                return None
            history = self._connection.execute(
                """
                DELETE FROM photo_history
                WHERE photo_id IN (SELECT content_hash FROM photos WHERE library_id = ?)
                """,
                (library_id,),
            ).rowcount
            photos = self._connection.execute(
                "DELETE FROM photos WHERE library_id = ?", (library_id,)
            ).rowcount
            self._connection.execute(
                """
                UPDATE libraries
                SET status = 'revoked',
                    status_detail = 'link_revoked',
                    throttled_until = NULL,
                    provider_state = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (library_id,),
            )
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return RemovalCounts(photos=photos, history=history, displays=0)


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
