"""Display repository: reference-library displays and their tokens (ADR-0014, ADR-0015).

A display authenticates by the SHA-256 hex digest of its token. Since v10 the token is also
stored encrypted (token_ciphertext, encrypted by the caller), so the operator page can show
the URL again; this module never sees a plaintext token. Displays of the default library are
configured in FRAMEFLOW_DISPLAY_TOKENS, not here.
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


class DisplayChangedError(Exception):
    """A stored display URL changed (or vanished) while it was being replaced."""

    def __init__(self, display_id: str) -> None:
        super().__init__(f"display '{display_id}' changed during the update; nothing was written")
        self.display_id = display_id


class NoSuchLibraryError(LookupError):
    """Raised when a display is added for a library that is not stored (or is default)."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"No such reference library: {library_id}")
        self.library_id = library_id


_COLUMNS = "display_id, library_id, token_sha256, created_at, token_ciphertext"


@dataclass(frozen=True)
class DisplayRow:
    """One stored display. Digest and ciphertext are left out of repr so they never reach a log."""

    display_id: str
    library_id: str
    token_sha256: str = field(repr=False)
    created_at: str = ""
    token_ciphertext: str | None = field(default=None, repr=False)

    @property
    def url_stored(self) -> bool:
        """True if the display's URL is stored encrypted and can be shown again."""

        return self.token_ciphertext is not None


class DisplayRepository:
    """Repository for the displays table."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def get(self, display_id: str) -> DisplayRow | None:
        """Return the display with this ID, or None. One primary-key lookup."""

        row = self._connection.execute(
            f"SELECT {_COLUMNS} FROM displays WHERE display_id = ?",  # noqa: S608 (constant)
            (display_id,),
        ).fetchone()
        return None if row is None else _to_row(row)

    def list(self) -> list[DisplayRow]:
        """Return every stored display, ordered by ID."""

        rows = self._connection.execute(
            f"SELECT {_COLUMNS} FROM displays ORDER BY display_id"  # noqa: S608 (constant)
        ).fetchall()
        return [_to_row(row) for row in rows]

    def list_ids(self) -> set[str]:
        """Return every stored display ID."""

        rows = self._connection.execute("SELECT display_id FROM displays").fetchall()
        return {str(row[0]) for row in rows}

    def ciphertexts(self) -> dict[str, str]:
        """Return every stored display URL blob by display ID (key rotation)."""

        rows = self._connection.execute(
            "SELECT display_id, token_ciphertext FROM displays WHERE token_ciphertext IS NOT NULL"
        ).fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def add(
        self,
        display_id: str,
        library_id: str,
        token_sha256: str,
        token_ciphertext: str | None = None,
    ) -> None:
        """Store a display for a reference library, in one BEGIN IMMEDIATE transaction.

        token_ciphertext is the token encrypted for this display ID; digest and ciphertext
        are written together. None stores the digest only (URL not stored).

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
                "INSERT INTO displays (display_id, library_id, token_sha256, token_ciphertext)"
                " VALUES (?, ?, ?, ?)",
                (display_id, library_id, token_sha256, token_ciphertext),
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

    def replace_token(self, display_id: str, token_sha256: str, token_ciphertext: str) -> bool:
        """Swap a display's digest and stored URL together (Make a new URL, ADR-0015).

        One BEGIN IMMEDIATE transaction; the old token stops working when it commits. Returns
        False, writing nothing, if there is no such display.
        """

        self._connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._connection.execute(
                "UPDATE displays SET token_sha256 = ?, token_ciphertext = ?,"
                " updated_at = CURRENT_TIMESTAMP WHERE display_id = ?",
                (token_sha256, token_ciphertext, display_id),
            )
        except sqlite3.IntegrityError:
            self._connection.rollback()
            raise sqlite3.IntegrityError("display could not be stored") from None
        except BaseException:
            self._connection.rollback()
            raise
        self._connection.commit()
        return cursor.rowcount > 0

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
        token_ciphertext=None if row[4] is None else str(row[4]),
    )
