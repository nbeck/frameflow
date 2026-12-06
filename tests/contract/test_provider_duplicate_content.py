"""Provider contract: duplicate content (#114).

Two or more library files can hold the same bytes. Providers report every file; deduplication
is the synchronizer's job, so the rule holds for every provider. The contract:

- the sync completes, and every other file is stored;
- one photo is kept per content hash, at the shortest path, ties broken lexicographically
  (so "IMG_0412.jpg" wins over "IMG_0412 copy.jpg");
- the other paths are reported as skipped with a DuplicateContent error;
- the outcome does not depend on discovery order;
- if the kept path disappears, a remaining duplicate takes over with the same photo ID.

All images are synthetic.
"""

import sqlite3
from collections.abc import Callable, Generator, Iterable
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfile

import pytest
from PIL import Image

from frameflow.domain import DisplayEvent, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import MetadataExtractor
from frameflow.providers import FileCandidate, FileProvider, LocalFileProvider
from frameflow.scanning import PhotoScanner
from frameflow.services import PhotoSynchronizer, SyncResult
from frameflow.storage import PhotoRepository, initialize_database

pytestmark = pytest.mark.contract


def _file_name(photo: Photo) -> str:
    """Return a local photo's file name."""

    assert photo.source_path is not None
    return photo.source_path.name


ProviderFactory = Callable[[Path], FileProvider]


class _ReversedProvider:
    """Wrap a provider and reverse its discovery order."""

    def __init__(self, inner: FileProvider) -> None:
        self._inner = inner

    def discover(self) -> Iterable[FileCandidate]:
        return list(reversed(list(self._inner.discover())))


def _local(root: Path) -> FileProvider:
    return LocalFileProvider(library_id="default", root_path=root)


def _local_reversed(root: Path) -> FileProvider:
    return _ReversedProvider(_local(root))


@pytest.fixture(params=[_local, _local_reversed], ids=["local", "local-reversed"])
def provider_factory(request: pytest.FixtureRequest) -> ProviderFactory:
    factory: ProviderFactory = request.param
    return factory


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """a.jpg and b-copy.jpg hold the same bytes; c.jpg is different."""

    root = tmp_path / "library"
    root.mkdir()
    Image.new("RGB", (64, 48), color=(200, 30, 30)).save(root / "a.jpg", format="JPEG")
    copyfile(root / "a.jpg", root / "b-copy.jpg")
    Image.new("RGB", (64, 48), color=(30, 30, 200)).save(root / "c.jpg", format="JPEG")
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


def _available_names(repository: PhotoRepository) -> list[str]:
    return [_file_name(photo) for photo in repository.list_all("default")]


def test_provider_reports_every_duplicate_path(
    library: Path, provider_factory: ProviderFactory
) -> None:
    names = sorted(candidate.filename for candidate in provider_factory(library).discover())

    assert names == ["a.jpg", "b-copy.jpg", "c.jpg"]


def test_sync_keeps_one_photo_per_content_and_reports_the_duplicate(
    library: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    repository = PhotoRepository(database)

    result = _scan(provider_factory(library), repository)

    assert _available_names(repository) == ["a.jpg", "c.jpg"]
    assert result.processed == 2
    assert result.skipped_count == 1
    assert [s.source_path for s in result.skipped_files] == [library / "b-copy.jpg"]
    assert result.skipped_files[0].error == (
        f"DuplicateContent: same content as {library / 'a.jpg'}"
    )


def test_sync_with_duplicate_is_stable_across_runs(
    library: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    repository = PhotoRepository(database)

    first = _scan(provider_factory(library), repository)
    second = _scan(provider_factory(library), repository)

    assert second == first
    assert _available_names(repository) == ["a.jpg", "c.jpg"]


def test_reconciliation_runs_when_a_duplicate_is_present(
    library: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    repository = PhotoRepository(database)
    _scan(provider_factory(library), repository)

    (library / "c.jpg").unlink()
    _scan(provider_factory(library), repository)

    assert _available_names(repository) == ["a.jpg"]


def test_remaining_duplicate_takes_over_when_kept_path_is_removed(
    library: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    repository = PhotoRepository(database)
    history = RotationHistoryRepository(database)
    _scan(provider_factory(library), repository)
    kept = next(p for p in repository.list_all("default") if _file_name(p) == "a.jpg")
    history.record(
        "default",
        DisplayEvent(photo_id=kept.id, client_id="kitchen", displayed_at=datetime.now(UTC)),
    )

    (library / "a.jpg").unlink()
    result = _scan(provider_factory(library), repository)

    assert _available_names(repository) == ["b-copy.jpg", "c.jpg"]
    assert result.skipped_count == 0
    moved = repository.get_by_id("default", kept.id)
    assert moved is not None
    assert moved.source_path == library / "b-copy.jpg"
    assert [event.photo_id for event in history.recent_for_client("default", "kitchen")] == [
        kept.id
    ]


def test_shorter_name_wins_over_copy_suffix(
    tmp_path: Path, provider_factory: ProviderFactory, database: sqlite3.Connection
) -> None:
    root = tmp_path / "library"
    root.mkdir()
    original = root / "IMG_0412.jpg"
    copy = root / "IMG_0412 copy.jpg"
    Image.new("RGB", (64, 48), color=(20, 160, 60)).save(original, format="JPEG")
    copyfile(original, copy)
    # Plain lexicographic order would pick the copy: " " sorts before ".".
    assert min(str(original), str(copy)) == str(copy)
    repository = PhotoRepository(database)

    result = _scan(provider_factory(root), repository)

    assert _available_names(repository) == ["IMG_0412.jpg"]
    assert [(s.source_path, s.error) for s in result.skipped_files] == [
        (copy, f"DuplicateContent: same content as {original}")
    ]
