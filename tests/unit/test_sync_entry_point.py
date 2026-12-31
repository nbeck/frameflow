"""Tests for the background synchronization entry point."""

import io
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from frameflow.config import Settings
from frameflow.metadata import MetadataExtractor
from frameflow.services.photo_service import write_lock
from frameflow.storage import PhotoRepository, initialize_database
from frameflow.workers import build_scan_scheduler

pytestmark = pytest.mark.unit


def _make_jpeg(path: Path, color: tuple[int, int, int] = (255, 0, 0)) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), color=color).save(buf, format="JPEG")
    path.write_bytes(buf.getvalue())


def test_sync_processes_photos_in_library(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    _make_jpeg(library / "photo-1.jpg", color=(255, 0, 0))
    _make_jpeg(library / "photo-2.jpg", color=(0, 255, 0))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        settings = Settings(photo_library=str(library))
        scheduler = build_scan_scheduler(settings, database)

        processed = scheduler.run_once()

        assert processed == 2
        assert PhotoRepository(database).count() == 2
    finally:
        database.close()


def test_sync_is_idempotent(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    _make_jpeg(library / "photo-1.jpg")

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        settings = Settings(photo_library=str(library))
        scheduler = build_scan_scheduler(settings, database)

        scheduler.run_once()
        scheduler.run_once()

        assert PhotoRepository(database).count() == 1
    finally:
        database.close()


def test_sync_marks_deleted_photos_unavailable(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    photo_path = library / "photo-1.jpg"
    _make_jpeg(photo_path)

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        settings = Settings(photo_library=str(library))
        scheduler = build_scan_scheduler(settings, database)

        scheduler.run_once()
        assert PhotoRepository(database).count() == 1

        photo_path.unlink()
        scheduler.run_once()

        repo = PhotoRepository(database)
        assert repo.count() == 1
        assert repo.list_all("default") == []
    finally:
        database.close()


def test_each_scan_write_holds_the_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#197: a scan write must not interleave with a request on the shared connection."""

    library = tmp_path / "library"
    library.mkdir()
    _make_jpeg(library / "photo-1.jpg")
    held: list[tuple[str, bool]] = []
    for name in ("upsert", "mark_unavailable"):
        original = getattr(PhotoRepository, name)

        def spy(*args: Any, _name: str = name, _original: Any = original) -> Any:
            held.append((_name, write_lock.locked()))
            return _original(*args)

        monkeypatch.setattr(PhotoRepository, name, spy)
    extract = MetadataExtractor.extract

    def extracting(*args: Any) -> Any:
        held.append(("extract", write_lock.locked()))
        return extract(*args)

    monkeypatch.setattr(MetadataExtractor, "extract", extracting)
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        build_scan_scheduler(Settings(photo_library=str(library)), database).run_once()
    finally:
        database.close()

    # Reading a file is slow, so displays are not made to wait for it.
    assert held == [("extract", False), ("upsert", True), ("mark_unavailable", True)]


def test_a_failed_scan_releases_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    _make_jpeg(library / "photo-1.jpg")
    database = initialize_database(tmp_path / "frameflow.db")

    def leaves_a_transaction_open(*_args: object) -> None:
        database.execute("BEGIN IMMEDIATE")
        raise sqlite3.OperationalError("database is locked")

    try:
        scheduler = build_scan_scheduler(Settings(photo_library=str(library)), database)
        with monkeypatch.context() as patch:
            patch.setattr(PhotoRepository, "upsert", leaves_a_transaction_open)
            with pytest.raises(sqlite3.OperationalError):
                scheduler.run_once()

        assert not database.in_transaction
        assert not write_lock.locked()
        assert scheduler.run_once() == 1
    finally:
        database.close()
