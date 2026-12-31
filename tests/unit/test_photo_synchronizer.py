import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile
from unittest.mock import Mock

import pytest
from PIL import Image

from frameflow.domain import DisplayEvent, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate
from frameflow.services import PhotoSynchronizer
from frameflow.services.photo_synchronizer import MAX_SKIPPED_FILES_REPORTED, duplicate_sort_key
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit


def _file_name(photo: Photo) -> str:
    """Return a local photo's file name."""

    assert photo.source_path is not None
    return photo.source_path.name


HeicFactory = Callable[[Path, tuple[int, int]], Path]


def _make_candidate(path: Path) -> FileCandidate:
    stat = path.stat()
    return FileCandidate(
        library_id="family",
        path=path,
        filename=path.name,
        size=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, UTC),
    )


def test_photo_synchronizer_sync(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (100, 50)).save(image_path)

    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository,
            extractor=MetadataExtractor(),
            library_id="family",
        )

        result = synchronizer.sync([_make_candidate(image_path)])

        assert result.processed == 1
        assert repository.count() == 1
    finally:
        database.close()


def test_sync_marks_missing_photos_unavailable(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (100, 50)).save(image_path)

    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository,
            extractor=MetadataExtractor(),
            library_id="family",
        )

        synchronizer.sync([_make_candidate(image_path)])
        assert len(repository.list_all("family")) == 1

        image_path.unlink()
        synchronizer.sync([])

        assert repository.count() == 1
        assert repository.list_all("family") == []
    finally:
        database.close()


def test_sync_marks_a_missing_file_once_and_stays_quiet_after(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#168: the first scan without the file marks and logs it; later scans do neither."""

    kept = tmp_path / "kept.jpg"
    gone = tmp_path / "gone.jpg"
    Image.new("RGB", (100, 50), color=(10, 10, 10)).save(kept)
    Image.new("RGB", (100, 50), color=(200, 10, 10)).save(gone)
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(kept), _make_candidate(gone)])
        gone.unlink()
        caplog.set_level("WARNING", logger="frameflow.scanning.synchronizer")
        caplog.clear()

        synchronizer.sync([_make_candidate(kept)])
        first = [r.getMessage() for r in caplog.records]
        caplog.clear()
        synchronizer.sync([_make_candidate(kept)])

        assert first == ["Marked 1 photo(s) as unavailable"]
        assert caplog.records == []
        assert [_file_name(p) for p in repository.list_all("family")] == ["kept.jpg"]
    finally:
        database.close()


def test_sync_restores_photo_when_file_reappears(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (100, 50)).save(image_path)

    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository,
            extractor=MetadataExtractor(),
            library_id="family",
        )

        synchronizer.sync([_make_candidate(image_path)])
        image_path.unlink()
        synchronizer.sync([])
        assert repository.list_all("family") == []

        Image.new("RGB", (100, 50)).save(image_path)
        synchronizer.sync([_make_candidate(image_path)])

        assert len(repository.list_all("family")) == 1
    finally:
        database.close()


def _make_stub_candidate(path: Path) -> FileCandidate:
    """Return a FileCandidate for a path that may not exist on disk."""
    return FileCandidate(
        library_id="family",
        path=path,
        filename=path.name,
        size=0,
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_sync_skips_file_that_disappears_during_extraction(tmp_path: Path) -> None:
    good_path = tmp_path / "good.jpg"
    Image.new("RGB", (100, 50)).save(good_path)
    missing_path = tmp_path / "gone.jpg"
    Image.new("RGB", (100, 50)).save(missing_path)

    candidates = [_make_candidate(good_path), _make_candidate(missing_path)]
    missing_path.unlink()

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync(candidates)

        assert result.processed == 1
        assert repository.count() == 1
    finally:
        database.close()


def test_sync_skips_file_on_permission_error(tmp_path: Path) -> None:
    good_path = tmp_path / "good.jpg"
    Image.new("RGB", (100, 50)).save(good_path)
    bad_path = tmp_path / "bad.jpg"

    def extract_or_raise(candidate: FileCandidate) -> object:
        if candidate.path == good_path:
            return MetadataExtractor().extract(candidate)
        raise PermissionError("access denied")

    extractor = Mock()
    extractor.extract.side_effect = extract_or_raise

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=extractor, library_id="family"
        )

        result = synchronizer.sync(
            [_make_stub_candidate(good_path), _make_stub_candidate(bad_path)]
        )

        assert result.processed == 1
        assert repository.count() == 1
    finally:
        database.close()


def test_sync_skips_corrupt_image(tmp_path: Path) -> None:
    good_path = tmp_path / "good.jpg"
    Image.new("RGB", (100, 50)).save(good_path)
    corrupt_path = tmp_path / "corrupt.jpg"
    corrupt_path.write_bytes(b"this is not a valid image")

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(good_path), _make_stub_candidate(corrupt_path)])

        assert result.processed == 1
        assert repository.count() == 1
    finally:
        database.close()


def test_sync_returns_zero_when_all_files_fail(tmp_path: Path) -> None:
    corrupt_path = tmp_path / "corrupt.jpg"
    corrupt_path.write_bytes(b"not an image")

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_stub_candidate(corrupt_path)])

        assert result.processed == 0
        assert repository.count() == 0
    finally:
        database.close()


def test_sync_failed_file_is_not_marked_unavailable(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (100, 50)).save(image_path)

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        synchronizer.sync([_make_candidate(image_path)])
        assert len(repository.list_all("family")) == 1

        extractor = Mock()
        extractor.extract.side_effect = PermissionError("access denied")
        failing_synchronizer = PhotoSynchronizer(
            repository=repository, extractor=extractor, library_id="family"
        )
        failing_synchronizer.sync([_make_stub_candidate(image_path)])

        assert len(repository.list_all("family")) == 1
    finally:
        database.close()


def test_sync_reports_skipped_files(tmp_path: Path) -> None:
    good_path = tmp_path / "good.jpg"
    Image.new("RGB", (100, 50)).save(good_path)
    corrupt_path = tmp_path / "corrupt.jpg"
    corrupt_path.write_bytes(b"this is not a valid image")

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        synchronizer = PhotoSynchronizer(
            repository=PhotoRepository(database), extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(good_path), _make_candidate(corrupt_path)])

        assert result.processed == 1
        assert result.skipped_count == 1
        assert [(s.source_path, s.error) for s in result.skipped_files] == [
            (corrupt_path, "UnidentifiedImageError")
        ]
    finally:
        database.close()


def test_sync_reports_no_skips_when_all_files_succeed(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (100, 50)).save(image_path)

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        synchronizer = PhotoSynchronizer(
            repository=PhotoRepository(database), extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(image_path)])

        assert result.skipped_count == 0
        assert result.skipped_files == []
    finally:
        database.close()


def test_sync_caps_reported_skipped_files_and_keeps_the_most_recent(tmp_path: Path) -> None:
    total = MAX_SKIPPED_FILES_REPORTED + 5
    paths = [tmp_path / f"corrupt-{n:02d}.jpg" for n in range(total)]
    for path in paths:
        path.write_bytes(b"not an image")

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        synchronizer = PhotoSynchronizer(
            repository=PhotoRepository(database), extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(path) for path in paths])

        assert result.skipped_count == total
        assert [s.source_path for s in result.skipped_files] == paths[-MAX_SKIPPED_FILES_REPORTED:]
    finally:
        database.close()


def test_sync_ingests_heic(tmp_path: Path, make_heic: HeicFactory) -> None:
    heic_path = make_heic(tmp_path / "IMG_0001.HEIC", (640, 480))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(heic_path)])

        assert result.processed == 1
        assert result.skipped_count == 0
        [photo] = repository.list_all("family")
        assert (photo.width, photo.height, photo.image_format) == (640, 480, "HEIF")
    finally:
        database.close()


def test_sync_skips_header_damaged_heic(
    tmp_path: Path, make_header_damaged_heic: HeicFactory
) -> None:
    damaged_path = make_header_damaged_heic(tmp_path / "damaged.heic", (640, 480))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(damaged_path)])

        assert result.processed == 0
        assert result.skipped_count == 1
        assert result.skipped_files[0].error == "UnidentifiedImageError"
        assert repository.count() == 0
    finally:
        database.close()


def test_sync_ingests_data_truncated_heic(
    tmp_path: Path, make_data_truncated_heic: HeicFactory
) -> None:
    # Extraction reads only the header, so a HEIC whose image data is cut off still
    # syncs. Decoding it raises ValueError (not OSError). Decode failures are handled
    # when the display JPEG is generated, in #104.
    truncated_path = make_data_truncated_heic(tmp_path / "truncated.heic", (640, 480))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )

        result = synchronizer.sync([_make_candidate(truncated_path)])

        assert result.processed == 1
        assert result.skipped_count == 0
        with Image.open(truncated_path) as image, pytest.raises(ValueError):
            image.load()
    finally:
        database.close()


def _jpeg(path: Path, color: tuple[int, int, int]) -> Path:
    Image.new("RGB", (40, 30), color=color).save(path, format="JPEG")
    return path


def test_sync_keeps_photo_id_and_history_when_file_is_renamed(tmp_path: Path) -> None:
    library = tmp_path / "library"
    (library / "2026").mkdir(parents=True)
    old_path = _jpeg(library / "a.jpg", (200, 0, 0))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        history = RotationHistoryRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(old_path)])
        (photo,) = repository.list_all("family")
        history.record(
            "family",
            DisplayEvent(photo_id=photo.id, client_id="kitchen", displayed_at=datetime.now(UTC)),
        )

        new_path = old_path.rename(library / "2026" / "a.jpg")
        result = synchronizer.sync([_make_candidate(new_path)])

        assert result.processed == 1
        assert result.skipped_count == 0
        assert [(p.id, p.source_path) for p in repository.list_all("family")] == [
            (photo.id, new_path)
        ]
        assert [e.photo_id for e in history.recent_for_client("family", "kitchen")] == [photo.id]
    finally:
        database.close()


def test_sync_marks_old_photo_unavailable_when_file_is_overwritten_with_a_duplicate(
    tmp_path: Path,
) -> None:
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))
    c_path = _jpeg(tmp_path / "c.jpg", (0, 0, 200))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(a_path), _make_candidate(c_path)])

        copyfile(a_path, c_path)
        result = synchronizer.sync([_make_candidate(c_path), _make_candidate(a_path)])

        assert [p.source_path for p in repository.list_all("family")] == [a_path]
        assert [(s.source_path, s.error) for s in result.skipped_files] == [
            (c_path, f"DuplicateContent: same content as {a_path}")
        ]
    finally:
        database.close()


def _display_all(database: sqlite3.Connection, repository: PhotoRepository) -> dict[str, str]:
    """Record a display event for every available photo; return {file name: photo ID}."""

    history = RotationHistoryRepository(database)
    photos = {_file_name(p): p.id for p in repository.list_all("family")}
    for photo_id in photos.values():
        history.record(
            "family",
            DisplayEvent(photo_id=photo_id, client_id="kitchen", displayed_at=datetime.now(UTC)),
        )
    return photos


def _history_ids(database: sqlite3.Connection) -> list[str]:
    history = RotationHistoryRepository(database)
    return sorted(event.photo_id for event in history.recent_for_client("family", "kitchen"))


def test_sync_swaps_paths_of_two_photos(tmp_path: Path) -> None:
    # #117: each photo moves onto the path the other one holds.
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))
    c_path = _jpeg(tmp_path / "c.jpg", (0, 0, 200))
    other_path = _jpeg(tmp_path / "other.jpg", (0, 200, 0))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(a_path), _make_candidate(c_path)])
        before = _display_all(database, repository)

        swap = tmp_path / "swap.tmp"
        a_path.rename(swap)
        c_path.rename(a_path)
        swap.rename(c_path)
        result = synchronizer.sync(
            [_make_candidate(a_path), _make_candidate(c_path), _make_candidate(other_path)]
        )

        assert result.processed == 3
        assert result.skipped_files == []
        after = {_file_name(p): p.id for p in repository.list_all("family")}
        assert after["a.jpg"] == before["c.jpg"]
        assert after["c.jpg"] == before["a.jpg"]
        assert _history_ids(database) == sorted(before.values())
    finally:
        database.close()


def test_sync_resolves_three_way_rename_cycle(tmp_path: Path) -> None:
    # #117: a -> b, b -> c, c -> a in one sync.
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))
    b_path = _jpeg(tmp_path / "b.jpg", (0, 200, 0))
    c_path = _jpeg(tmp_path / "c.jpg", (0, 0, 200))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(p) for p in (a_path, b_path, c_path)])
        before = _display_all(database, repository)

        parked = tmp_path / "parked.tmp"
        c_path.rename(parked)
        b_path.rename(c_path)
        a_path.rename(b_path)
        parked.rename(a_path)
        result = synchronizer.sync([_make_candidate(p) for p in (a_path, b_path, c_path)])

        assert result.processed == 3
        assert result.skipped_files == []
        after = {_file_name(p): p.id for p in repository.list_all("family")}
        assert after == {
            "b.jpg": before["a.jpg"],
            "c.jpg": before["b.jpg"],
            "a.jpg": before["c.jpg"],
        }
        assert _history_ids(database) == sorted(before.values())
        assert repository.count() == 3
    finally:
        database.close()


def test_sync_edit_in_place_of_displayed_photo_makes_a_new_photo(tmp_path: Path) -> None:
    # #116: the edited file is a new photo; the old one keeps its history, detached.
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(a_path)])
        old_id = _display_all(database, repository)["a.jpg"]

        _jpeg(a_path, (0, 0, 200))
        result = synchronizer.sync([_make_candidate(a_path)])

        assert result.processed == 1
        assert result.skipped_files == []
        (photo,) = repository.list_all("family")
        assert photo.source_path == a_path
        assert photo.id != old_id
        assert photo.id == MetadataExtractor().extract(_make_candidate(a_path)).id
        assert _history_ids(database) == [old_id]
        assert repository.get_by_id("family", old_id) is None
    finally:
        database.close()


def test_sync_reverting_an_edit_restores_the_original_photo_and_history(tmp_path: Path) -> None:
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))
    original_bytes = a_path.read_bytes()

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(a_path)])
        old_id = _display_all(database, repository)["a.jpg"]
        _jpeg(a_path, (0, 0, 200))
        synchronizer.sync([_make_candidate(a_path)])

        a_path.write_bytes(original_bytes)
        result = synchronizer.sync([_make_candidate(a_path)])

        assert result.skipped_files == []
        assert [(p.id, p.source_path) for p in repository.list_all("family")] == [(old_id, a_path)]
        assert _history_ids(database) == [old_id]
        assert repository.count() == 1  # the never-displayed edit was deleted
    finally:
        database.close()


def test_sync_reused_name_after_delete_is_a_new_photo(tmp_path: Path) -> None:
    # #116: a deleted, displayed photo's name is reused by a different photo.
    path = _jpeg(tmp_path / "IMG_0001.jpg", (200, 0, 0))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(path)])
        old_id = _display_all(database, repository)["IMG_0001.jpg"]
        path.unlink()
        synchronizer.sync([])
        assert repository.list_all("family") == []

        _jpeg(path, (0, 200, 0))
        result = synchronizer.sync([_make_candidate(path)])
        again = synchronizer.sync([_make_candidate(path)])

        assert result.skipped_files == again.skipped_files == []
        (photo,) = repository.list_all("family")
        assert photo.source_path == path
        assert photo.id != old_id
        assert _history_ids(database) == [old_id]  # the new photo starts with none
    finally:
        database.close()


def test_sync_does_not_hide_database_failures(tmp_path: Path) -> None:
    image_path = _jpeg(tmp_path / "photo.jpg", (10, 10, 10))
    repository = Mock()
    repository.upsert.side_effect = sqlite3.OperationalError("database is locked")
    synchronizer = PhotoSynchronizer(
        repository=repository, extractor=MetadataExtractor(), library_id="family"
    )

    with pytest.raises(sqlite3.OperationalError):
        synchronizer.sync([_make_candidate(image_path)])


def test_duplicate_sort_key_prefers_shortest_path_then_lexicographic() -> None:
    paths = [
        Path("/lib/IMG_0412 copy.jpg"),
        Path("/lib/b.jpg"),
        Path("/lib/IMG_0412.jpg"),
        Path("/lib/a.jpg"),
    ]

    assert sorted(paths, key=duplicate_sort_key) == [
        Path("/lib/a.jpg"),
        Path("/lib/b.jpg"),
        Path("/lib/IMG_0412.jpg"),
        Path("/lib/IMG_0412 copy.jpg"),
    ]


def test_sync_moves_photo_onto_path_held_by_stale_unavailable_row(tmp_path: Path) -> None:
    # #117: c.jpg is overwritten with a.jpg's content, then a.jpg is deleted. The photo
    # moves to c.jpg, replacing c.jpg's old, unavailable row.
    a_path = _jpeg(tmp_path / "a.jpg", (200, 0, 0))
    c_path = _jpeg(tmp_path / "c.jpg", (0, 0, 200))

    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        synchronizer = PhotoSynchronizer(
            repository=repository, extractor=MetadataExtractor(), library_id="family"
        )
        synchronizer.sync([_make_candidate(a_path), _make_candidate(c_path)])
        before = _display_all(database, repository)
        copyfile(a_path, c_path)
        synchronizer.sync([_make_candidate(a_path), _make_candidate(c_path)])

        a_path.unlink()
        result = synchronizer.sync([_make_candidate(c_path)])

        assert result.processed == 1
        assert result.skipped_files == []
        assert [(p.id, p.source_path) for p in repository.list_all("family")] == [
            (before["a.jpg"], c_path)
        ]
        assert repository.list_paths("family") == {c_path}
        assert _history_ids(database) == sorted(before.values())
    finally:
        database.close()
