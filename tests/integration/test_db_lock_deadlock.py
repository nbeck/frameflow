"""The database lock deadlock of issue #197, replayed in the production lock order.

Two connections write to one database: the server's shared connection and the reference sync
worker's own. While the worker is about to commit, the scheduled scan writes to the shared
connection and fails, with a request's read in progress on that same connection. Before the
fix, both connections kept their open transactions and nothing could write until a restart.
"""

import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from frameflow.domain import DisplayEvent, Library, LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    LibraryRepository,
    PhotoRepository,
    ReferenceApplyOutcome,
    ReferenceApplyResult,
    initialize_database,
)

pytestmark = pytest.mark.integration

_BUSY_SECONDS = 0.2
_LINK = "blob"
_NOW = datetime(2026, 12, 31, 10, 51, tzinfo=UTC)


class _WorkerConnection(sqlite3.Connection):
    """Runs before_commit once, between a transaction's last statement and its COMMIT."""

    before_commit: Callable[[], None] | None = None

    def commit(self) -> None:
        hook, self.before_commit = self.before_commit, None
        if hook is not None:
            hook()
        super().commit()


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


def _apply(worker: sqlite3.Connection) -> ReferenceApplyResult:
    return PhotoRepository(worker).apply_reference_changes("smiths", _LINK, [], set(), None, _NOW)


@pytest.fixture(params=["delete", "wal"])
def connections(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[sqlite3.Connection, _WorkerConnection]]:
    path = tmp_path / "frameflow.db"
    shared = initialize_database(path)
    assert shared.execute(f"PRAGMA journal_mode={request.param}").fetchone() == (request.param,)
    shared.execute(f"PRAGMA busy_timeout={int(_BUSY_SECONDS * 1000)}")
    LibraryRepository(shared).add(
        Library(id="smiths", name="Smiths", provider="ck", link_token_enc=_LINK)
    )
    for index in range(5):
        PhotoRepository(shared).upsert(_photo(f"photo{index}"))
    worker = sqlite3.connect(path, timeout=_BUSY_SECONDS, factory=_WorkerConnection)
    yield shared, worker
    worker.close()
    shared.close()


@pytest.mark.parametrize("read_ends", ["before the commit", "after the commit"])
def test_a_failed_write_on_each_connection_does_not_deadlock(
    connections: tuple[sqlite3.Connection, _WorkerConnection], tmp_path: Path, read_ends: str
) -> None:
    shared, worker = connections
    request_read: list[sqlite3.Cursor] = []

    def scan_fails_during_a_request_read() -> None:
        cursor = shared.execute("SELECT photo_key FROM photos")
        cursor.fetchone()
        request_read.append(cursor)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            PhotoRepository(shared).upsert(_photo("new"))
        if read_ends == "before the commit":
            cursor.close()

    worker.before_commit = scan_fails_during_a_request_read
    try:
        _apply(worker)
    except sqlite3.OperationalError as exc:
        # A rollback journal's COMMIT waits for readers, so it may fail. It must not stick.
        assert "locked" in str(exc)
    request_read[0].close()

    problems: list[str] = []

    def check(name: str, action: Callable[[], object]) -> None:
        try:
            action()
        except sqlite3.OperationalError as exc:
            problems.append(f"{name}: {exc}")

    def fresh_read() -> None:
        fresh = sqlite3.connect(tmp_path / "frameflow.db", timeout=_BUSY_SECONDS)
        try:
            fresh.execute("SELECT COUNT(*) FROM photos").fetchone()
        finally:
            fresh.close()

    if shared.in_transaction:
        problems.append("the shared connection is still in a transaction")
    if worker.in_transaction:
        problems.append("the worker connection is still in a transaction")
    check("a new connection reads", fresh_read)
    check(
        "rotation records history",
        lambda: RotationHistoryRepository(shared).record(
            DEFAULT_LIBRARY_ID, DisplayEvent("photo0", "kitchen", _NOW)
        ),
    )
    check("the next scan writes", lambda: PhotoRepository(shared).upsert(_photo("new")))
    check("the worker's next poll applies", lambda: _apply(worker))
    assert not problems, "\n".join(problems)
    assert _apply(worker).outcome is ReferenceApplyOutcome.APPLIED
