"""Every write commits or rolls back; none leaves a transaction, and its lock, open (#197)."""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import frameflow
from frameflow.domain import DisplayEvent, Library, LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayRepository,
    LibraryRepository,
    PhotoRepository,
    initialize_database,
    rollback_if_open,
    write_transaction,
)

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
_OLD, _NEW = "blob", "blob2"


def _photo(name: str) -> Photo:
    return Photo(
        id=name,
        library_id=DEFAULT_LIBRARY_ID,
        source=LocalSource(Path(f"/photos/{name}.jpg")),
        content_hash=name,
        file_size=1,
        width=4,
        height=3,
        image_format="JPEG",
        modified_at=_NOW,
    )


def _library(slug: str) -> Library:
    return Library(id=slug, name=slug, provider="ck", link_token_enc=_OLD)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "frameflow.db"


@pytest.fixture
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    """A seeded database in rollback-journal mode, where a reader can fail a COMMIT."""

    connection = initialize_database(path)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA busy_timeout=50")
    libraries = LibraryRepository(connection)
    libraries.add_reference(_library("smiths"), 10)
    libraries.set_status("smiths", "degraded", "anomaly")
    DisplayRepository(connection).add("den", "smiths", "digest", _OLD)
    for name in ("one", "two", "three"):
        PhotoRepository(connection).upsert(_photo(name))
    yield connection
    connection.close()


@pytest.fixture
def other(path: Path, connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    other = sqlite3.connect(path, timeout=0.05)
    yield other
    other.close()


# --- The helper -------------------------------------------------------------------------


@pytest.mark.parametrize("immediate", [False, True])
def test_commits_on_success(
    connection: sqlite3.Connection, other: sqlite3.Connection, immediate: bool
) -> None:
    with write_transaction(connection, immediate=immediate):
        connection.execute("DELETE FROM photos")

    assert not connection.in_transaction
    assert other.execute("SELECT COUNT(*) FROM photos").fetchone() == (0,)


@pytest.mark.parametrize("immediate", [False, True])
@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_rolls_back_and_raises_when_the_block_fails(
    connection: sqlite3.Connection, immediate: bool, error: type[BaseException]
) -> None:
    with pytest.raises(error), write_transaction(connection, immediate=immediate):
        connection.execute("DELETE FROM photos")
        raise error

    assert not connection.in_transaction
    assert PhotoRepository(connection).count() == 3


def test_rolls_back_when_the_commit_fails(
    connection: sqlite3.Connection, other: sqlite3.Connection
) -> None:
    reader = other.execute("SELECT photo_key FROM photos")
    reader.fetchone()

    with pytest.raises(sqlite3.OperationalError, match="locked"), write_transaction(connection):
        connection.execute("DELETE FROM photos")

    assert not connection.in_transaction
    reader.close()
    assert PhotoRepository(connection).count() == 3


def test_a_failed_begin_leaves_no_transaction(
    connection: sqlite3.Connection, other: sqlite3.Connection
) -> None:
    other.execute("BEGIN IMMEDIATE")

    with (
        pytest.raises(sqlite3.OperationalError, match="locked"),
        write_transaction(connection, immediate=True),
    ):
        pytest.fail("the block ran without the write lock")

    assert not connection.in_transaction


def test_rollback_if_open_is_a_no_op_when_idle(connection: sqlite3.Connection) -> None:
    rollback_if_open(connection)

    assert PhotoRepository(connection).count() == 3


def test_rollback_if_open_logs_and_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    broken = MagicMock(in_transaction=True)
    broken.rollback.side_effect = sqlite3.OperationalError("disk I/O error at /secret/path")
    caplog.set_level(logging.ERROR, logger="frameflow.storage")

    rollback_if_open(broken)

    assert "Database rollback failed: OperationalError" in caplog.text
    assert "/secret/path" not in caplog.text


# --- Every write method -----------------------------------------------------------------

_WRITES: dict[str, Callable[[sqlite3.Connection], object]] = {
    "photos.upsert": lambda c: PhotoRepository(c).upsert(_photo("new")),
    "photos.apply_reference_changes": lambda c: PhotoRepository(c).apply_reference_changes(
        "smiths", _OLD, [], set(), None, _NOW
    ),
    "photos.mark_unavailable": lambda c: PhotoRepository(c).mark_unavailable(
        DEFAULT_LIBRARY_ID, {Path("/photos/one.jpg")}
    ),
    "photos.delete_missing": lambda c: PhotoRepository(c).delete_missing(set()),
    "history.record": lambda c: RotationHistoryRepository(c).record(
        DEFAULT_LIBRARY_ID, DisplayEvent("one", "kitchen", _NOW)
    ),
    "libraries.add": lambda c: LibraryRepository(c).add(_library("jones")),
    "libraries.add_reference": lambda c: LibraryRepository(c).add_reference(_library("jones"), 10),
    "libraries.add_reference_with_display": lambda c: LibraryRepository(
        c
    ).add_reference_with_display(_library("jones"), 10, "hall", "digest2", _OLD),
    "libraries.set_link": lambda c: LibraryRepository(c).set_link("smiths", _NEW),
    "libraries.replace_links": lambda c: LibraryRepository(c).replace_links(
        {"smiths": (_OLD, _NEW)}, {"den": (_OLD, _NEW)}
    ),
    "libraries.set_status": lambda c: LibraryRepository(c).set_status("smiths", "ok"),
    "libraries.accept_sync": lambda c: LibraryRepository(c).accept_sync("smiths"),
    "libraries.remove_with_data": lambda c: LibraryRepository(c).remove_with_data("smiths"),
    "libraries.purge_revoked": lambda c: LibraryRepository(c).purge_revoked("smiths", _OLD),
    "displays.add": lambda c: DisplayRepository(c).add("hall", "smiths", "digest2", _OLD),
    "displays.replace_token": lambda c: DisplayRepository(c).replace_token("den", "digest2", _NEW),
    "displays.remove": lambda c: DisplayRepository(c).remove("den"),
}


@pytest.mark.parametrize("write", _WRITES.values(), ids=_WRITES.keys())
def test_a_write_that_cannot_start_leaves_no_transaction(
    connection: sqlite3.Connection,
    other: sqlite3.Connection,
    write: Callable[[sqlite3.Connection], object],
) -> None:
    """The #197 case: a read in progress on the same connection used to keep its lock."""

    other.execute("BEGIN IMMEDIATE")
    reading = connection.execute("SELECT photo_key FROM photos")
    reading.fetchone()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        write(connection)

    reading.close()
    assert not connection.in_transaction
    other.execute("DELETE FROM photo_history")
    other.commit()  # nothing on the failed connection blocks it
    write(connection)
    assert not connection.in_transaction


@pytest.mark.parametrize("write", _WRITES.values(), ids=_WRITES.keys())
def test_a_write_whose_commit_fails_leaves_no_transaction(
    connection: sqlite3.Connection,
    other: sqlite3.Connection,
    write: Callable[[sqlite3.Connection], object],
) -> None:
    reading = other.execute("SELECT photo_key FROM photos")
    reading.fetchone()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        write(connection)

    assert not connection.in_transaction
    reading.close()
    write(connection)  # rolled back whole, so it applies cleanly the second time
    assert not connection.in_transaction


def test_no_write_bypasses_write_transaction() -> None:
    """ADR-0016. Startup and migrations run alone, before any other connection exists."""

    allowed = {"storage/transactions.py", "storage/database.py", "storage/migrations.py"}
    root = Path(frameflow.__file__).parent
    offenders = [
        name
        for file in sorted(root.rglob("*.py"))
        if (name := file.relative_to(root).as_posix()) not in allowed
        and any(text in file.read_text() for text in (".commit()", 'execute("BEGIN'))
    ]

    assert offenders == []
