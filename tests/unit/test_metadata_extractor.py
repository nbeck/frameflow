from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image, UnidentifiedImageError

from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate

HeicFactory = Callable[[Path, tuple[int, int]], Path]

pytestmark = pytest.mark.unit


def _candidate(path: Path) -> FileCandidate:
    stat = path.stat()
    return FileCandidate(
        library_id="family",
        path=path,
        filename=path.name,
        size=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, UTC),
    )


def test_metadata_extractor(tmp_path: Path) -> None:
    image_path = tmp_path / "photo.jpg"

    Image.new("RGB", (640, 480)).save(image_path)

    stat = image_path.stat()

    candidate = FileCandidate(
        library_id="family",
        path=image_path,
        filename=image_path.name,
        size=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, UTC),
    )

    photo = MetadataExtractor().extract(candidate)

    assert photo.library_id == "family"
    assert photo.source_path == image_path
    assert photo.width == 640
    assert photo.height == 480
    assert photo.image_format == "JPEG"
    assert photo.file_size == stat.st_size
    assert photo.content_hash is not None
    assert len(photo.content_hash) == 64


def test_metadata_extractor_reads_heic(tmp_path: Path, make_heic: HeicFactory) -> None:
    image_path = make_heic(tmp_path / "IMG_0001.HEIC", (640, 480))

    photo = MetadataExtractor().extract(_candidate(image_path))

    assert photo.width == 640
    assert photo.height == 480
    assert photo.image_format == "HEIF"
    assert photo.content_hash is not None
    assert len(photo.content_hash) == 64


def test_metadata_extractor_rejects_header_damaged_heic(
    tmp_path: Path, make_header_damaged_heic: HeicFactory
) -> None:
    image_path = make_header_damaged_heic(tmp_path / "damaged.heic", (640, 480))

    with pytest.raises(UnidentifiedImageError):
        MetadataExtractor().extract(_candidate(image_path))
