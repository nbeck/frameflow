"""DisplayRepository (ADR-0014, RM4b). Synthetic digests only."""

import hashlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from frameflow.storage import (
    DisplayExistsError,
    DisplayRepository,
    LibraryRepository,
    NoSuchLibraryError,
    initialize_database,
)

pytestmark = pytest.mark.unit

DIGEST = hashlib.sha256(b"DISPLAYSYNTH").hexdigest()
OTHER = hashlib.sha256(b"OTHERSYNTH").hexdigest()


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    connection.execute("INSERT INTO libraries (id, name, provider) VALUES ('smiths', 's', 'ck')")
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def displays(connection: sqlite3.Connection) -> DisplayRepository:
    return DisplayRepository(connection)


def test_add_get_list_and_remove(displays: DisplayRepository) -> None:
    displays.add("smiths-kitchen", "smiths", DIGEST)
    displays.add("smiths-den", "smiths", OTHER)

    row = displays.get("smiths-kitchen")
    assert row is not None
    assert (row.display_id, row.library_id, row.token_sha256) == (
        "smiths-kitchen",
        "smiths",
        DIGEST,
    )
    assert row.created_at
    assert [r.display_id for r in displays.list()] == ["smiths-den", "smiths-kitchen"]
    assert displays.list_ids() == {"smiths-den", "smiths-kitchen"}

    assert displays.remove("smiths-kitchen") is True
    assert displays.remove("smiths-kitchen") is False
    assert displays.get("smiths-kitchen") is None


def test_row_repr_never_shows_the_digest(displays: DisplayRepository) -> None:
    """B6."""

    displays.add("smiths-kitchen", "smiths", DIGEST)
    row = displays.get("smiths-kitchen")

    assert DIGEST not in repr(row)
    assert DIGEST not in repr(displays.list())


def test_add_an_existing_id_raises_and_keeps_the_first(displays: DisplayRepository) -> None:
    displays.add("smiths-kitchen", "smiths", DIGEST)

    with pytest.raises(DisplayExistsError) as excinfo:
        displays.add("smiths-kitchen", "smiths", OTHER)

    assert excinfo.value.display_id == "smiths-kitchen"
    row = displays.get("smiths-kitchen")
    assert row is not None and row.token_sha256 == DIGEST


def test_a_digest_collision_never_echoes_the_digest(displays: DisplayRepository) -> None:
    displays.add("smiths-kitchen", "smiths", DIGEST)

    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        displays.add("smiths-den", "smiths", DIGEST)

    assert DIGEST not in str(excinfo.value)
    assert displays.list_ids() == {"smiths-kitchen"}


@pytest.mark.parametrize("library_id", ["nobody", "default"])
def test_add_for_a_missing_library_raises_cleanly(
    connection: sqlite3.Connection, displays: DisplayRepository, library_id: str
) -> None:
    """B6: nothing is written and no transaction is left open."""

    with pytest.raises(NoSuchLibraryError) as excinfo:
        displays.add("smiths-kitchen", library_id, DIGEST)

    assert excinfo.value.library_id == library_id
    assert not connection.in_transaction
    assert displays.list() == []


def test_add_for_a_deleted_library_raises_cleanly(
    connection: sqlite3.Connection, displays: DisplayRepository
) -> None:
    """B6: a library removed after the CLI checked it still fails cleanly."""

    assert LibraryRepository(connection).remove_with_data("smiths") is not None

    with pytest.raises(NoSuchLibraryError):
        displays.add("smiths-kitchen", "smiths", DIGEST)

    assert not connection.in_transaction


def test_add_rolls_back_on_an_unexpected_error(
    connection: sqlite3.Connection, displays: DisplayRepository
) -> None:
    connection.execute("DROP TABLE displays")

    with pytest.raises(sqlite3.OperationalError):
        displays.add("smiths-kitchen", "smiths", DIGEST)
    assert not connection.in_transaction

    with pytest.raises(sqlite3.OperationalError):
        displays.remove("smiths-kitchen")
    assert not connection.in_transaction
