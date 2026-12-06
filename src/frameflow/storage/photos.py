"""Photo repository."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from frameflow.domain import LocalSource, Photo, PhotoSource, ReferenceSource, split_photo_id

_PHOTO_COLUMNS = """
    library_id,
    source_path,
    content_hash,
    file_size,
    width,
    height,
    image_format,
    modified_at,
    provider_asset_id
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


class PhotoRepository:
    """Repository for storing and retrieving photos."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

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
        ValueError (reference sync is RM5).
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
            self._connection.execute(
                """
                DELETE FROM photos
                WHERE source_path = ? AND content_hash <> ?
                AND NOT EXISTS (
                    SELECT 1 FROM photo_history WHERE photo_id = photos.content_hash
                )
                """,
                path_held_by_other_content,
            )
            self._connection.execute(
                """
                UPDATE photos
                SET source_path = NULL, available = 0, updated_at = CURRENT_TIMESTAMP
                WHERE source_path = ? AND content_hash <> ?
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
                WHERE content_hash = ?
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
                        content_hash,
                        available
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    values,
                )
        except sqlite3.IntegrityError as exc:
            self._connection.rollback()
            raise PhotoConflictError(source_path, exc) from exc

        self._connection.commit()

    def get_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        """Return a photo in a library by its canonical domain ID (stored as content_hash).

        Uses the same read rule as list_all, so a detached or unavailable photo is not
        returned.
        """

        query = f"SELECT {_PHOTO_COLUMNS} FROM photos WHERE {_READ_RULE} AND content_hash = ?"  # noqa: S608 (constant SQL)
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
        """Mark the library's photos at the given paths as unavailable.

        Returns the number of records updated.
        """

        if not paths:
            return 0

        updated = 0
        for path in paths:
            cursor = self._connection.execute(
                "UPDATE photos"
                " SET available = 0, updated_at = CURRENT_TIMESTAMP"
                " WHERE library_id = ? AND source_path = ?",
                (library_id, str(path)),
            )
            updated += cursor.rowcount

        self._connection.commit()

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

        for path in missing_paths:
            self._connection.execute(
                "DELETE FROM photos WHERE source_path = ?",
                (str(path),),
            )

        self._connection.commit()

        return len(missing_paths)

    def count(self) -> int:
        """Return the number of stored photos."""

        row = self._connection.execute("SELECT COUNT(*) FROM photos").fetchone()

        assert row is not None

        return int(row[0])


def _row_to_photo(row: sqlite3.Row | tuple[object, ...]) -> Photo:
    """Map a row selected with _PHOTO_COLUMNS to a Photo."""

    content_hash = str(row[2])
    modified_at_value = str(row[7])
    provider_asset_id = row[8]
    source: PhotoSource
    if provider_asset_id is not None:
        provider, _ = split_photo_id(content_hash)
        if provider is None:
            raise ValueError(f"Reference photo ID has no provider prefix: {content_hash}")
        source = ReferenceSource(provider=provider, provider_asset_id=str(provider_asset_id))
    else:
        source = LocalSource(Path(str(row[1])))

    return Photo(
        id=content_hash,
        library_id=str(row[0]),
        source=source,
        content_hash=content_hash,
        file_size=int(str(row[3])),
        width=int(str(row[4])),
        height=int(str(row[5])),
        image_format=str(row[6]),
        modified_at=(datetime.fromisoformat(modified_at_value) if modified_at_value else None),
    )
