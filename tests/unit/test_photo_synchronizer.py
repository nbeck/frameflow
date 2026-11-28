from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate
from frameflow.services import PhotoSynchronizer
from frameflow.services.photo_synchronizer import MAX_SKIPPED_FILES_REPORTED
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.unit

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
        )

        synchronizer.sync([_make_candidate(image_path)])
        assert len(repository.list_all()) == 1

        image_path.unlink()
        synchronizer.sync([])

        assert repository.count() == 1
        assert repository.list_all() == []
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
        )

        synchronizer.sync([_make_candidate(image_path)])
        image_path.unlink()
        synchronizer.sync([])
        assert repository.list_all() == []

        Image.new("RGB", (100, 50)).save(image_path)
        synchronizer.sync([_make_candidate(image_path)])

        assert len(repository.list_all()) == 1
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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=extractor)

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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

        synchronizer.sync([_make_candidate(image_path)])
        assert len(repository.list_all()) == 1

        extractor = Mock()
        extractor.extract.side_effect = PermissionError("access denied")
        failing_synchronizer = PhotoSynchronizer(repository=repository, extractor=extractor)
        failing_synchronizer.sync([_make_stub_candidate(image_path)])

        assert len(repository.list_all()) == 1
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
            repository=PhotoRepository(database), extractor=MetadataExtractor()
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
            repository=PhotoRepository(database), extractor=MetadataExtractor()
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
            repository=PhotoRepository(database), extractor=MetadataExtractor()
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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

        result = synchronizer.sync([_make_candidate(heic_path)])

        assert result.processed == 1
        assert result.skipped_count == 0
        [photo] = repository.list_all()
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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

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
        synchronizer = PhotoSynchronizer(repository=repository, extractor=MetadataExtractor())

        result = synchronizer.sync([_make_candidate(truncated_path)])

        assert result.processed == 1
        assert result.skipped_count == 0
        with Image.open(truncated_path) as image, pytest.raises(ValueError):
            image.load()
    finally:
        database.close()
