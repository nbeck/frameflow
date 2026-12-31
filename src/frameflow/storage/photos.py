"""Photo repository."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from frameflow.domain import (
    LocalSource,
    Photo,
    PhotoSource,
    ReferenceSource,
    reference_photo_id,
    split_photo_id,
)

from .transactions import rollback_if_open, write_transaction

_PHOTO_COLUMNS = """
    library_id,
    source_path,
    photo_key,
    file_size,
    width,
    height,
    image_format,
    modified_at,
    provider_asset_id,
    rendition_checksum
"""

# The ADR-0013 read rule, for one library. A row's kind is provider_asset_id: set only on
# reference rows. Local rows: available AND attached (source_path NOT NULL). Reference rows:
# available (their source_path is always NULL). A library holding both kinds returns both.
AVAILABLE_RULE = "available = 1 AND (source_path IS NOT NULL OR provider_asset_id IS NOT NULL)"
_READ_RULE = f"library_id = ? AND {AVAILABLE_RULE}"


class PhotoConflictError(Exception):
    """Raised when a photo cannot be stored because it conflicts with a stored photo."""

    def __init__(self, source_path: Path, cause: Exception) -> None:
        super().__init__(f"{source_path}: {cause}")
        self.source_path = source_path


@dataclass(frozen=True)
class ReferenceRow:
    """A stored reference row, as reference sync needs it to diff a listing (ADR-0013).

    provider_asset_id is left out of repr: logs never include raw provider asset IDs.
    """

    photo_id: str
    provider_asset_id: str = field(repr=False)
    available: bool
    rendition_checksum: str | None
    change_tag: str | None
    has_history: bool


@dataclass(frozen=True)
class ReferencePhotoValues:
    """One listed reference asset, as stored by apply_reference_changes.

    width and height are the original's pixels; file_size is the rendition's size.
    modified_at is the photo's date (taken, else added); None keeps the stored value, or uses
    the first-seen time for a new row.
    """

    provider_asset_id: str = field(repr=False)
    file_size: int
    width: int
    height: int
    image_format: str
    modified_at: datetime | None
    rendition_checksum: str
    change_tag: str


class ReferenceApplyOutcome(Enum):
    """Whether apply_reference_changes wrote anything."""

    APPLIED = "applied"
    LIBRARY_GONE = "library_gone"  # removed, or not a reference library: nothing written
    LINK_CHANGED = "link_changed"  # set-link ran during the poll: nothing written


@dataclass(frozen=True)
class ReferenceApplyResult:
    """What apply_reference_changes did.

    stale_photo_ids are the photos whose cached display JPEG must be deleted: removed rows and
    rows whose rendition checksum or change tag changed. The caller deletes the files after
    the commit.
    """

    outcome: ReferenceApplyOutcome
    inserted: int = 0
    updated: int = 0
    reappeared: int = 0
    removed_kept: int = 0
    removed_deleted: int = 0
    stale_photo_ids: tuple[str, ...] = ()


class PhotoRepository:
    """Repository for storing and retrieving photos."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def rollback_if_open(self) -> None:
        """Release a transaction a failed request left open. The caller holds write_lock."""

        rollback_if_open(self._connection)

    def upsert(self, photo: Photo) -> None:
        """Store a photo found at its source_path (ADR-0012).

        A photo is identified by its content hash, and a stored row's hash is never
        rewritten. In one transaction:

        1. If a row holding different content has this path, the path is freed: the row is
           detached (source_path NULL, unavailable) if it has display history, so it keeps
           its ID and history, and deleted otherwise. This covers a file edited in place and
           a deleted photo's name reused by a different photo.
        2. If a row already holds this content, it moves to this path and becomes available:
           a rename or move, a duplicate taking over, a reverted edit, or a detached photo
           whose content reappears.
        3. Otherwise a new row is inserted.

        Raises PhotoConflictError if the write still violates a constraint. Nothing is
        written in that case. Only local photos are stored here; a reference photo raises
        ValueError (reference rows are written by apply_reference_changes).
        """

        source_path = photo.source_path
        if source_path is None:
            raise ValueError(f"upsert stores local photos only: photo_id={photo.id}")

        values = (
            photo.library_id,
            str(source_path),
            photo.file_size,
            photo.width,
            photo.height,
            photo.image_format,
            photo.modified_at.isoformat() if photo.modified_at else "",
            photo.content_hash,
        )
        path_held_by_other_content = (str(source_path), photo.content_hash)

        try:
            with write_transaction(self._connection):
                self._connection.execute(
                    """
                    DELETE FROM photos
                    WHERE source_path = ? AND photo_key <> ?
                    AND NOT EXISTS (
                        SELECT 1 FROM photo_history WHERE photo_id = photos.photo_key
                    )
                    """,
                    path_held_by_other_content,
                )
                self._connection.execute(
                    """
                    UPDATE photos
                    SET source_path = NULL, available = 0, updated_at = CURRENT_TIMESTAMP
                    WHERE source_path = ? AND photo_key <> ?
                    """,
                    path_held_by_other_content,
                )
                cursor = self._connection.execute(
                    """
                    UPDATE photos
                    SET
                        library_id = ?,
                        source_path = ?,
                        file_size = ?,
                        width = ?,
                        height = ?,
                        image_format = ?,
                        modified_at = ?,
                        available = 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE photo_key = ?
                    """,
                    values,
                )
                if cursor.rowcount == 0:
                    self._connection.execute(
                        """
                        INSERT INTO photos (
                            library_id,
                            source_path,
                            file_size,
                            width,
                            height,
                            image_format,
                            modified_at,
                            photo_key,
                            available
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        values,
                    )
        except sqlite3.IntegrityError as exc:
            raise PhotoConflictError(source_path, exc) from exc

    def reference_rows(self, library_id: str) -> list[ReferenceRow]:
        """Return the library's stored reference rows, available or not, ordered by ID."""

        rows = self._connection.execute(
            """
            SELECT
                photo_key,
                provider_asset_id,
                available,
                rendition_checksum,
                change_tag,
                EXISTS (SELECT 1 FROM photo_history WHERE photo_id = photos.photo_key)
            FROM photos
            WHERE library_id = ? AND provider_asset_id IS NOT NULL
            ORDER BY photo_key
            """,
            (library_id,),
        ).fetchall()

        return [
            ReferenceRow(
                photo_id=str(row[0]),
                provider_asset_id=str(row[1]),
                available=bool(row[2]),
                rendition_checksum=None if row[3] is None else str(row[3]),
                change_tag=None if row[4] is None else str(row[4]),
                has_history=bool(row[5]),
            )
            for row in rows
        ]

    def apply_reference_changes(
        self,
        library_id: str,
        expected_link_token_enc: str | None,
        present: list[ReferencePhotoValues],
        removed_asset_ids: set[str],
        provider_state: str | None,
        synced_at: datetime,
    ) -> ReferenceApplyResult:
        """Apply one listing to a reference library in one BEGIN IMMEDIATE transaction.

        Rows are matched by (library_id, provider_asset_id) (ADR-0013, rule 4):

        - A present asset with no row is inserted with ID reference_photo_id(...), available.
        - A present asset with a row is made available again if it was not (counted as
          reappeared, never as updated). An available row is written only when a stored
          value changed (counted as updated). If its rendition checksum or change tag
          changed, its ID is returned as stale.
        - A removed asset's available row is set unavailable if it has display history, and
          deleted otherwise (rule 5). Its ID is returned as stale. An asset that is also
          present, an unknown asset and an already unavailable row are left alone.

        The library's sync record is written in the same transaction: provider_state,
        last_synced_at, status ok, status_detail and throttled_until cleared.

        First, inside the transaction, the library must still be a reference library with
        expected_link_token_enc as its link; otherwise nothing is written and the outcome
        says why. Any error, such as an IntegrityError, rolls back and is raised.
        """

        connection = self._connection
        with write_transaction(connection, immediate=True):
            library = connection.execute(
                "SELECT provider, link_token_enc FROM libraries"
                " WHERE id = ? AND provider != 'local'",
                (library_id,),
            ).fetchone()
            if library is None:
                connection.rollback()
                return ReferenceApplyResult(ReferenceApplyOutcome.LIBRARY_GONE)
            if library[1] != expected_link_token_enc:
                connection.rollback()
                return ReferenceApplyResult(ReferenceApplyOutcome.LINK_CHANGED)
            provider = str(library[0])

            stored = {row.provider_asset_id: row for row in self.reference_rows(library_id)}
            inserted = updated = reappeared = removed_kept = removed_deleted = 0
            stale: list[str] = []

            for values in present:
                row = stored.get(values.provider_asset_id)
                modified_at = _format_datetime(values.modified_at)
                if row is None:
                    connection.execute(
                        """
                        INSERT INTO photos (
                            library_id,
                            source_path,
                            photo_key,
                            file_size,
                            width,
                            height,
                            image_format,
                            modified_at,
                            available,
                            provider_asset_id,
                            rendition_checksum,
                            change_tag
                        )
                        VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                        """,
                        (
                            library_id,
                            reference_photo_id(provider, library_id, values.provider_asset_id),
                            values.file_size,
                            values.width,
                            values.height,
                            values.image_format,
                            modified_at or synced_at.isoformat(),
                            values.provider_asset_id,
                            values.rendition_checksum,
                            values.change_tag,
                        ),
                    )
                    inserted += 1
                    continue

                stored_values = (
                    values.file_size,
                    values.width,
                    values.height,
                    values.image_format,
                    modified_at,
                    values.rendition_checksum,
                    values.change_tag,
                )
                # Written only when it reappears or a stored value changed (#167).
                cursor = connection.execute(
                    """
                    UPDATE photos
                    SET
                        file_size = ?,
                        width = ?,
                        height = ?,
                        image_format = ?,
                        modified_at = COALESCE(?, modified_at),
                        rendition_checksum = ?,
                        change_tag = ?,
                        available = 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE photo_key = ?
                      AND (
                        available = 0
                        OR file_size IS NOT ?
                        OR width IS NOT ?
                        OR height IS NOT ?
                        OR image_format IS NOT ?
                        OR modified_at IS NOT COALESCE(?, modified_at)
                        OR rendition_checksum IS NOT ?
                        OR change_tag IS NOT ?
                      )
                    """,
                    (*stored_values, row.photo_id, *stored_values),
                )
                if not row.available:
                    reappeared += 1
                elif cursor.rowcount:
                    updated += 1
                if (row.rendition_checksum, row.change_tag) != (
                    values.rendition_checksum,
                    values.change_tag,
                ):
                    stale.append(row.photo_id)

            present_ids = {values.provider_asset_id for values in present}
            for asset_id in sorted(removed_asset_ids - present_ids):
                row = stored.get(asset_id)
                if row is None or not row.available:
                    continue
                if row.has_history:
                    connection.execute(
                        "UPDATE photos SET available = 0, updated_at = CURRENT_TIMESTAMP"
                        " WHERE photo_key = ?",
                        (row.photo_id,),
                    )
                    removed_kept += 1
                else:
                    connection.execute("DELETE FROM photos WHERE photo_key = ?", (row.photo_id,))
                    removed_deleted += 1
                stale.append(row.photo_id)

            connection.execute(
                """
                UPDATE libraries
                SET provider_state = ?,
                    last_synced_at = ?,
                    status = 'ok',
                    status_detail = NULL,
                    throttled_until = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (provider_state, synced_at.isoformat(), library_id),
            )

        return ReferenceApplyResult(
            outcome=ReferenceApplyOutcome.APPLIED,
            inserted=inserted,
            updated=updated,
            reappeared=reappeared,
            removed_kept=removed_kept,
            removed_deleted=removed_deleted,
            stale_photo_ids=tuple(stale),
        )

    def get_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        """Return a photo in a library by its canonical domain ID (stored as photo_key).

        Uses the same read rule as list_all, so a detached or unavailable photo is not
        returned.
        """

        query = f"SELECT {_PHOTO_COLUMNS} FROM photos WHERE {_READ_RULE} AND photo_key = ?"  # noqa: S608 (constant SQL)
        row = self._connection.execute(query, (library_id, photo_id)).fetchone()

        return None if row is None else _row_to_photo(row)

    def list_all(self, library_id: str) -> list[Photo]:
        """Return the library's readable photos (ADR-0013 read rule)."""

        query = f"SELECT {_PHOTO_COLUMNS} FROM photos WHERE {_READ_RULE} ORDER BY source_path"  # noqa: S608 (constant SQL)
        rows = self._connection.execute(query, (library_id,)).fetchall()

        return [_row_to_photo(row) for row in rows]

    def list_paths(self, library_id: str) -> set[Path]:
        """Return the library's stored photo source paths. Detached photos have none."""

        rows = self._connection.execute(
            "SELECT source_path FROM photos WHERE library_id = ? AND source_path IS NOT NULL",
            (library_id,),
        ).fetchall()

        return {Path(str(row[0])) for row in rows}

    def mark_unavailable(self, library_id: str, paths: set[Path]) -> int:
        """Mark the library's available photos at the given paths as unavailable.

        Rows already unavailable are left alone. Returns the number of rows changed.
        """

        if not paths:
            return 0

        updated = 0
        with write_transaction(self._connection):
            for path in paths:
                cursor = self._connection.execute(
                    "UPDATE photos"
                    " SET available = 0, updated_at = CURRENT_TIMESTAMP"
                    " WHERE library_id = ? AND source_path = ? AND available = 1",
                    (library_id, str(path)),
                )
                updated += cursor.rowcount

        return updated

    def delete_missing(self, current_paths: set[Path]) -> int:
        """Delete photos whose source paths are not in the current path set.

        Detached photos (no source path) are kept.
        """

        rows = self._connection.execute(
            "SELECT source_path FROM photos WHERE source_path IS NOT NULL"
        ).fetchall()
        existing_paths = {Path(str(row[0])) for row in rows}
        missing_paths = existing_paths - current_paths

        with write_transaction(self._connection):
            for path in missing_paths:
                self._connection.execute(
                    "DELETE FROM photos WHERE source_path = ?",
                    (str(path),),
                )

        return len(missing_paths)

    def count(self) -> int:
        """Return the number of stored photos."""

        row = self._connection.execute("SELECT COUNT(*) FROM photos").fetchone()

        assert row is not None

        return int(row[0])


def _format_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _row_to_photo(row: sqlite3.Row | tuple[object, ...]) -> Photo:
    """Map a row selected with _PHOTO_COLUMNS to a Photo."""

    photo_key = str(row[2])
    modified_at_value = str(row[7])
    provider_asset_id = row[8]
    source: PhotoSource
    if provider_asset_id is not None:
        provider, _ = split_photo_id(photo_key)
        if provider is None:
            raise ValueError(f"Reference photo ID has no provider prefix: {photo_key}")
        checksum = row[9]
        source = ReferenceSource(
            provider=provider,
            provider_asset_id=str(provider_asset_id),
            rendition_checksum=None if checksum is None else str(checksum),
        )
    else:
        source = LocalSource(Path(str(row[1])))

    return Photo(
        id=photo_key,
        library_id=str(row[0]),
        source=source,
        content_hash=photo_key,
        file_size=int(str(row[3])),
        width=int(str(row[4])),
        height=int(str(row[5])),
        image_format=str(row[6]),
        modified_at=(datetime.fromisoformat(modified_at_value) if modified_at_value else None),
    )
