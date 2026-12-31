"""One way to write to the database: commit, or roll back whatever failed (ADR-0016)."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from frameflow.infrastructure.logging import get_logger

_logger = get_logger("frameflow.storage")


class ServerConnection(sqlite3.Connection):
    """The server's shared connection. Remembers how long its writes have been failing.

    A fresh connection can write while this one is stuck (a stale WAL snapshot, #197), so
    /health asks both. write_transaction records each outcome here; the reference sync worker
    and the CLI use plain connections, which record nothing.
    """

    clock: Callable[[], float] = staticmethod(time.monotonic)
    # First and latest failed write since the last success. One value, so a reader on another
    # thread never sees half an update.
    _failures: tuple[float, float] | None = None

    def write_succeeded(self) -> None:
        self._failures = None

    def write_failed(self) -> None:
        now = self.clock()
        self._failures = (self._failures[0] if self._failures else now, now)

    def write_failure_seconds(self, recent_seconds: float) -> float:
        """Return the time from the first to the latest failure, with no success since.

        0 for one isolated failure, and 0 once the latest is more than recent_seconds old: a
        quiet server may have nothing to write for hours. Reads memory only.
        """

        failures = self._failures
        if failures is None or self.clock() - failures[1] > recent_seconds:
            return 0.0
        return failures[1] - failures[0]


@contextmanager
def write_transaction(connection: sqlite3.Connection, *, immediate: bool = False) -> Iterator[None]:
    """Run the block's statements as one transaction.

    Any failure rolls back and is raised, including a failed BEGIN or COMMIT: a transaction
    left open keeps its database lock, and every other connection then waits for it (#197).
    immediate takes the write lock first, for a block that reads before it writes. Not
    nestable: a block must not call another method that writes.
    """

    try:
        if immediate:
            connection.execute("BEGIN IMMEDIATE")
        yield
        wrote = connection.in_transaction  # False if the block wrote nothing or rolled back
        connection.commit()
    except BaseException as exc:
        rollback_if_open(connection)
        # A constraint or a caller's own error says nothing about whether writes work.
        if (
            isinstance(connection, ServerConnection)
            and isinstance(exc, sqlite3.Error)
            and not isinstance(exc, sqlite3.IntegrityError)
        ):
            connection.write_failed()
        raise
    if wrote and isinstance(connection, ServerConnection):
        connection.write_succeeded()


def rollback_if_open(connection: sqlite3.Connection) -> None:
    """Roll back the connection's transaction, if any. Never raises a database error.

    It runs while another error is being handled, which must be the one reported. On the
    server's shared connection, the caller holds write_lock.
    """

    try:
        if connection.in_transaction:
            connection.rollback()
    except sqlite3.Error as exc:
        _logger.error("Database rollback failed: %s", type(exc).__name__)
