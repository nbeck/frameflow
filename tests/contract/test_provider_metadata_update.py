"""Provider contract: metadata update (#116, ADR-0012).

A library file can change in place: rotated, re-exported, or overwritten with a different
photo under the same name. The provider reports the file at the same path with its new size
and modification time. The contract:

- the sync completes with no skipped files, on the first sync after the change and after;
- the path now holds a photo whose ID is the new content hash, with the new dimensions,
  size and modification time;
- if the old content was displayed, it keeps its ID and history but is out of rotation;
  if not, it is gone;
- if the old content comes back, it gets its original ID and history back.

All images are synthetic.
"""

import os
import sqlite3
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from frameflow.domain import DisplayEvent, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileProvider, LocalFileProvider
from frameflow.scanning import PhotoScanner
from frameflow.services import PhotoSynchronizer, SyncResult
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.contract


def _file_name(photo: Photo) -> str:
    """Return a local photo's file name."""

    assert photo.source_path is not None
    return photo.source_path.name


ProviderFactory = Callable[[Path], FileProvider]


def _local(root: Path) -> FileProvider:
    return LocalFileProvider(library_id="default", root_path=root)


@pytest.fixture(params=[_local], ids=["local"])
def provider_factory(request: pytest.FixtureRequest) -> ProviderFactory:
    factory: ProviderFactory = request.param
    return factory


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "library"
    root.mkdir()
    Image.new("RGB", (64, 48), color=(200, 30, 30)).save(root / "a.jpg", format="JPEG")
    Image.new("RGB", (64, 48), color=(30, 200, 30)).save(root / "b.jpg", format="JPEG")
    return root


@pytest.fixture
def database(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    connection = initialize_database(tmp_path / "frameflow.db")
    try:
        yield connection
    finally:
        connection.close()


def _scan(provider: FileProvider, repository: PhotoRepository) -> SyncResult:
    synchronizer = PhotoSynchronizer(
        repository=repository, extractor=MetadataExtractor(), library_id="default"
    )
    return PhotoScanner(provider=provider, synchronizer=synchronizer).scan()


def _photo_at(repository: PhotoRepository, name: str) -> Photo:
    (photo,) = [p for p in repository.list_all("default") if _file_name(p) == name]
    return photo


def _edit(path: Path) -> None:
    """Overwrite a file with different content and dimensions, and a later mtime."""

    Image.new("RGB", (48, 96), color=(30, 30, 200)).save(path, format="JPEG")
    later = path.stat().st_mtime + 60
    os.utime(path, (later, later))


@pytest.mark.parametrize("displayed", [True, False], ids=["displayed", "never-displayed"])
def test_edited_file_is_stored_as_new_photo_with_new_metadata(
    library: Path,
    provider_factory: ProviderFactory,
    database: sqlite3.Connection,
    displayed: bool,
) -> None:
    repository = PhotoRepository(database)
    history = RotationHistoryRepository(database)
    _scan(provider_factory(library), repository)
    old = _photo_at(repository, "a.jpg")
    if displayed:
        history.record(
            "default",
            DisplayEvent(photo_id=old.id, client_id="kitchen", displayed_at=datetime.now(UTC)),
        )

    _edit(library / "a.jpg")
    first = _scan(provider_factory(library), repository)
    second = _scan(provider_factory(library), repository)

    assert first.skipped_files == second.skipped_files == []
    assert first.processed == second.processed == 2
    new = _photo_at(repository, "a.jpg")
    expected = MetadataExtractor().extract(
        next(c for c in provider_factory(library).discover() if c.filename == "a.jpg")
    )
    assert new == expected
    assert (new.width, new.height) == (48, 96)
    assert new.id != old.id
    assert new.modified_at is not None and old.modified_at is not None
    assert new.modified_at > old.modified_at
    assert repository.get_by_id("default", old.id) is None
    assert [e.photo_id for e in history.recent_for_client("default", "kitchen")] == (
        [old.id] if displayed else []
    )
    stored = database.execute("SELECT COUNT(*) FROM photos").fetchone()
    assert stored == ((3,) if displayed else (2,))


def test_restored_file_gets_its_original_photo_and_history_back(
    library: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    repository = PhotoRepository(database)
    history = RotationHistoryRepository(database)
    original_bytes = (library / "a.jpg").read_bytes()
    _scan(provider_factory(library), repository)
    old = _photo_at(repository, "a.jpg")
    history.record(
        "default",
        DisplayEvent(photo_id=old.id, client_id="kitchen", displayed_at=datetime.now(UTC)),
    )
    _edit(library / "a.jpg")
    _scan(provider_factory(library), repository)

    (library / "a.jpg").write_bytes(original_bytes)
    result = _scan(provider_factory(library), repository)

    assert result.skipped_files == []
    assert _photo_at(repository, "a.jpg").id == old.id
    assert [e.photo_id for e in history.recent_for_client("default", "kitchen")] == [old.id]
