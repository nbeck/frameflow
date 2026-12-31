"""The database runs in WAL mode; every backup is one self-contained file (ADR-0016)."""

import logging
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frameflow.storage import (
    LibraryRepository,
    initialize_database,
    open_existing,
    write_backup,
)
from frameflow.storage.database import _enable_wal
from frameflow.storage.migrations import backup_before_migration

pytestmark = pytest.mark.unit


def _mode(connection: sqlite3.Connection) -> str:
    return str(connection.execute("PRAGMA journal_mode").fetchone()[0])


def _sidecars(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.glob(f"{path.name}-*"))


def test_a_new_database_is_wal_and_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.storage")

    connection = initialize_database(tmp_path / "frameflow.db")

    assert _mode(connection) == "wal"
    assert "Database journal mode: wal" in caplog.text
    connection.close()


def test_an_existing_rollback_journal_database_becomes_wal(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    connection = initialize_database(path)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.close()

    connection = initialize_database(path)

    assert _mode(connection) == "wal"
    connection.close()


@pytest.mark.parametrize("failure", ["another mode", "error"])
def test_startup_continues_when_wal_cannot_be_enabled(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    connection = MagicMock()
    if failure == "error":
        connection.execute.side_effect = sqlite3.OperationalError("database is locked")
    else:
        connection.execute.return_value.fetchone.return_value = ("delete",)

    _enable_wal(connection)

    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert "WAL could not be enabled" in caplog.text


def test_a_reader_does_not_block_a_commit(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    writer = initialize_database(path)
    writer.execute("PRAGMA busy_timeout=50")
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM libraries").fetchone()

    assert LibraryRepository(writer).set_status("default", "degraded")

    reader.close()
    writer.close()


def test_the_cli_and_the_previous_image_can_use_a_wal_database(tmp_path: Path) -> None:
    """Rolling back needs no conversion: older code opens the file and stays in WAL."""

    path = tmp_path / "frameflow.db"
    server = initialize_database(path)
    cli = open_existing(path)
    LibraryRepository(cli).set_status("default", "degraded")
    cli.close()
    server.close()

    previous_image = sqlite3.connect(path)
    assert _mode(previous_image) == "wal"
    assert previous_image.execute("SELECT status FROM libraries").fetchone() == ("degraded",)
    previous_image.execute("UPDATE libraries SET status = 'ok'")
    previous_image.commit()
    previous_image.close()


def test_closing_the_last_connection_leaves_one_file(tmp_path: Path) -> None:
    path = tmp_path / "frameflow.db"
    connection = initialize_database(path)
    assert "frameflow.db-wal" in _sidecars(path)

    connection.close()

    assert _sidecars(path) == []


@pytest.mark.parametrize("kind", ["pre-migration", "key rotation"])
def test_a_backup_holds_the_wal_and_is_one_file(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "frameflow.db"
    connection = initialize_database(path)
    LibraryRepository(connection).set_status("default", "degraded")  # still in the -wal file

    backup: Path | None = tmp_path / "copy.bak"
    if kind == "pre-migration":
        backup = backup_before_migration(connection, 11)
    else:
        assert backup is not None
        write_backup(connection, backup)
    connection.close()

    assert backup is not None
    copy = sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)
    assert _mode(copy) == "delete"
    assert copy.execute("SELECT status FROM libraries").fetchone() == ("degraded",)
    copy.close()
    assert _sidecars(backup) == []
