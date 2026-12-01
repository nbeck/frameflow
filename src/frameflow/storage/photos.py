"""Photo repository."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from frameflow.domain import Photo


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
        written in that case.
        """

        values = (
            photo.library_id,
            str(photo.source_path),
            photo.file_size,
            photo.width,
            photo.height,
            photo.image_format,
            photo.modified_at.isoformat() if photo.modified_at else "",
            photo.content_hash,
        )
        path_held_by_other_content = (str(photo.source_path), photo.content_hash)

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
            raise PhotoConflictError(photo.source_path, exc) from exc

        self._connection.commit()

    def get_by_id(self, photo_id: str) -> Photo | None:
        """Return a photo by its canonical domain ID (currently stored as content_hash).

        A detached photo (no source path) is not returned.
        """

        row = self._connection.execute(
            """
            SELECT
                library_id,
                source_path,
                content_hash,
                file_size,
                width,
                height,
                image_format,
                modified_at
            FROM photos
            WHERE content_hash = ? AND source_path IS NOT NULL
            """,
            (photo_id,),
        ).fetchone()

        if row is None:
            return None

        content_hash = str(row[2])
        modified_at_value = str(row[7])

        return Photo(
            id=content_hash,
            library_id=str(row[0]),
            source_path=Path(str(row[1])),
            content_hash=content_hash,
            file_size=int(row[3]),
            width=int(row[4]),
            height=int(row[5]),
            image_format=str(row[6]),
            modified_at=(datetime.fromisoformat(modified_at_value) if modified_at_value else None),
        )

    def list_all(self) -> list[Photo]:
        """Return all available photos."""

        rows = self._connection.execute("""
            SELECT
                library_id,
                source_path,
                content_hash,
                file_size,
                width,
                height,
                image_format,
                modified_at
            FROM photos
            WHERE available = 1
            ORDER BY source_path
            """).fetchall()

        photos: list[Photo] = []
        for row in rows:
            content_hash = str(row[2])
            modified_at_value = str(row[7])
            photos.append(
                Photo(
                    id=content_hash,
                    library_id=str(row[0]),
                    source_path=Path(str(row[1])),
                    content_hash=content_hash,
                    file_size=int(row[3]),
                    width=int(row[4]),
                    height=int(row[5]),
                    image_format=str(row[6]),
                    modified_at=(
                        datetime.fromisoformat(modified_at_value) if modified_at_value else None
                    ),
                )
            )

        return photos

    def list_paths(self) -> set[Path]:
        """Return all stored photo source paths. Detached photos have none."""

        rows = self._connection.execute(
            "SELECT source_path FROM photos WHERE source_path IS NOT NULL"
        ).fetchall()

        return {Path(str(row[0])) for row in rows}

    def mark_unavailable(self, paths: set[Path]) -> int:
        """Mark photos at the given paths as unavailable.

        Returns the number of records updated.
        """

        if not paths:
            return 0

        updated = 0
        for path in paths:
            cursor = self._connection.execute(
                "UPDATE photos"
                " SET available = 0, updated_at = CURRENT_TIMESTAMP"
                " WHERE source_path = ?",
                (str(path),),
            )
            updated += cursor.rowcount

        self._connection.commit()

        return updated

    def delete_missing(self, current_paths: set[Path]) -> int:
        """Delete photos whose source paths are not in the current path set.

        Detached photos (no source path) are kept.
        """

        existing_paths = self.list_paths()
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
