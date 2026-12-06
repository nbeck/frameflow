"""LibraryRepository and the library ID slug rule (ADR-0014)."""

import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from frameflow.domain import Library, is_valid_library_id
from frameflow.storage import LibraryExistsError, LibraryRepository, initialize_database

pytestmark = pytest.mark.unit


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    yield connection
    connection.close()


def _smiths(**overrides: object) -> Library:
    values: dict[str, object] = {
        "id": "smiths",
        "name": "Smith Family",
        "provider": "ck",
        "status": "degraded",
        "status_detail": "resolve failed",
        "link_token_enc": "AQ==synthetic-ciphertext",
        "provider_state": '{"zone": "synthetic"}',
        "throttled_until": datetime(2026, 12, 6, 1, 2, 3),
        "last_synced_at": datetime(2026, 12, 5, 4, 5, 6),
    }
    values.update(overrides)
    return Library(**values)  # type: ignore[arg-type]


def test_add_get_round_trip(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    library = _smiths()

    repository.add(library)
    stored = repository.get("smiths")

    assert stored is not None
    assert stored.id == library.id
    assert stored.name == library.name
    assert stored.provider == library.provider
    assert stored.status == library.status
    assert stored.status_detail == library.status_detail
    assert stored.link_token_enc == library.link_token_enc
    assert stored.provider_state == library.provider_state
    assert stored.throttled_until == library.throttled_until
    assert stored.last_synced_at == library.last_synced_at
    assert isinstance(stored.created_at, datetime)
    assert isinstance(stored.updated_at, datetime)


def test_get_missing_returns_none(connection: sqlite3.Connection) -> None:
    assert LibraryRepository(connection).get("nobody") is None


def test_default_library_is_listed(connection: sqlite3.Connection) -> None:
    default = LibraryRepository(connection).get("default")

    assert default is not None
    assert (default.name, default.provider, default.status) == ("Default", "local", "ok")
    assert default.link_token_enc is None
    assert default.provider_state is None


def test_list_orders_by_id(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths(id="zeds"))
    repository.add(_smiths(id="adams"))

    assert [library.id for library in repository.list()] == ["adams", "default", "zeds"]


def test_add_duplicate_raises_and_keeps_the_first(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())

    with pytest.raises(LibraryExistsError, match="smiths"):
        repository.add(_smiths(name="Someone Else"))

    stored = repository.get("smiths")
    assert stored is not None
    assert stored.name == "Smith Family"


def test_add_rejects_unknown_provider(connection: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        LibraryRepository(connection).add(_smiths(provider="dropbox"))


def test_delete(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())

    assert repository.delete("smiths") is True
    assert repository.get("smiths") is None
    assert repository.delete("smiths") is False


def test_delete_default_is_refused(connection: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="default"):
        LibraryRepository(connection).delete("default")

    assert LibraryRepository(connection).get("default") is not None


def test_delete_cascades_to_displays(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())
    connection.execute(
        "INSERT INTO displays (display_id, library_id, token_sha256) VALUES (?, ?, ?)",
        ("smiths-kitchen", "smiths", "0" * 64),
    )
    connection.commit()

    repository.delete("smiths")

    assert connection.execute("SELECT COUNT(*) FROM displays").fetchone() == (0,)


def test_link_token_enc_is_not_in_repr() -> None:
    library = _smiths(link_token_enc="synthetic-secret-ciphertext")  # noqa: S106

    assert "synthetic-secret-ciphertext" not in repr(library)


@pytest.mark.parametrize("library_id", ["default", "smiths", "a-1", "0", "a" * 32])
def test_slug_rule_accepts(library_id: str) -> None:
    assert is_valid_library_id(library_id)
    assert Library(id=library_id, name="x", provider="local").id == library_id


@pytest.mark.parametrize(
    "library_id",
    ["", "a" * 33, "Smiths", "smith_s", "smiths\n", "../x", "a b", "smiths/x", "émile"],
)
def test_slug_rule_rejects(library_id: str) -> None:
    assert not is_valid_library_id(library_id)
    with pytest.raises(ValueError, match="Invalid library ID"):
        Library(id=library_id, name="x", provider="local")


def test_stored_row_with_bad_slug_fails_loudly(connection: sqlite3.Connection) -> None:
    connection.execute("INSERT INTO libraries (id, name, provider) VALUES ('Bad', 'x', 'local')")
    connection.commit()

    with pytest.raises(ValueError, match="Invalid library ID"):
        LibraryRepository(connection).get("Bad")
