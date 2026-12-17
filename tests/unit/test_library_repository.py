"""LibraryRepository and the library ID slug rule (ADR-0014)."""

import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from frameflow.domain import Library, is_valid_library_id
from frameflow.storage import (
    DisplayExistsError,
    DisplayRepository,
    LibraryExistsError,
    LibraryLimitError,
    LibraryRepository,
    RemovalCounts,
    initialize_database,
)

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


def _photo(connection: sqlite3.Connection, library_id: str, content_hash: str) -> None:
    connection.execute(
        """
        INSERT INTO photos (library_id, source_path, content_hash, file_size, width, height,
                            image_format, modified_at, provider_asset_id)
        VALUES (?, NULL, ?, 1, 1, 1, 'JPEG', '2026-12-06T00:00:00', ?)
        """,
        (library_id, content_hash, content_hash),
    )
    connection.execute(
        "INSERT INTO photo_history (photo_id, client_name) VALUES (?, 'synthetic')",
        (content_hash,),
    )


def _display(connection: sqlite3.Connection, library_id: str, display_id: str) -> None:
    connection.execute(
        "INSERT INTO displays (display_id, library_id, token_sha256) VALUES (?, ?, ?)",
        (display_id, library_id, display_id.ljust(64, "0")),
    )


def test_remove_with_data_deletes_photos_history_displays_and_row(
    connection: sqlite3.Connection,
) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())
    repository.add(_smiths(id="joneses"))
    _photo(connection, "smiths", "s1")
    _photo(connection, "smiths", "s2")
    _photo(connection, "joneses", "j1")
    _display(connection, "smiths", "smiths-kitchen")
    _display(connection, "joneses", "joneses-hall")
    connection.commit()

    counts = repository.remove_with_data("smiths")

    assert counts == RemovalCounts(photos=2, history=2, displays=1)
    assert repository.get("smiths") is None
    assert repository.photo_counts() == {"joneses": 1}
    assert repository.display_count("smiths") == 0
    assert repository.display_count("joneses") == 1
    assert connection.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (1,)


def test_remove_with_data_missing_library_returns_none(connection: sqlite3.Connection) -> None:
    assert LibraryRepository(connection).remove_with_data("smiths") is None
    assert not connection.in_transaction


def test_remove_with_data_default_is_refused(connection: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="default"):
        LibraryRepository(connection).remove_with_data("default")

    assert LibraryRepository(connection).get("default") is not None


def test_remove_with_data_rolls_back_on_failure(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())
    _photo(connection, "smiths", "s1")
    _display(connection, "smiths", "smiths-kitchen")
    connection.execute("""
        CREATE TRIGGER fail_library_delete BEFORE DELETE ON libraries
        BEGIN SELECT RAISE(ABORT, 'boom'); END
        """)
    connection.commit()

    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        repository.remove_with_data("smiths")

    assert repository.get("smiths") is not None
    assert repository.photo_counts() == {"smiths": 1}
    assert repository.display_count("smiths") == 1
    assert connection.execute("SELECT COUNT(*) FROM photo_history").fetchone() == (1,)


def test_add_reference_counts_only_reference_libraries(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)

    repository.add_reference(_smiths(), limit=1)

    assert repository.count_reference() == 1
    with pytest.raises(LibraryLimitError, match=r"\(1 of 1\)"):
        repository.add_reference(_smiths(id="joneses"), limit=1)
    assert repository.get("joneses") is None
    assert not connection.in_transaction


def test_add_reference_cap_zero_blocks_add(connection: sqlite3.Connection) -> None:
    with pytest.raises(LibraryLimitError, match="FRAMEFLOW_MAX_REFERENCE_LIBRARIES"):
        LibraryRepository(connection).add_reference(_smiths(), limit=0)


def test_add_reference_duplicate_raises_exists(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add_reference(_smiths(), limit=5)

    with pytest.raises(LibraryExistsError):
        repository.add_reference(_smiths(), limit=5)
    assert not connection.in_transaction


def test_add_reference_refuses_local(connection: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="reference"):
        LibraryRepository(connection).add_reference(_smiths(provider="local"), limit=5)


def test_add_reference_stores_only_identity_and_link(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add_reference(_smiths(), limit=5)

    stored = repository.get("smiths")

    assert stored is not None
    assert stored.link_token_enc == "AQ==synthetic-ciphertext"  # noqa: S105 - synthetic
    assert stored.status == "ok"
    assert stored.status_detail is None
    assert stored.provider_state is None
    assert stored.last_synced_at is None


def test_set_link_replaces_blob_and_resets_sync_state(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths())

    assert repository.set_link("smiths", "AQ==new-synthetic-ciphertext") is True

    stored = repository.get("smiths")
    assert stored is not None
    assert stored.link_token_enc == "AQ==new-synthetic-ciphertext"  # noqa: S105 - synthetic
    assert stored.provider_state is None
    assert stored.status == "ok"
    assert stored.status_detail is None
    assert stored.throttled_until is None
    assert stored.last_synced_at is None


def test_set_link_refuses_local_and_missing(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)

    assert repository.set_link("default", "AQ==synthetic") is False
    assert repository.set_link("smiths", "AQ==synthetic") is False
    assert repository.get("default").link_token_enc is None  # type: ignore[union-attr]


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


def test_reference_libraries_lists_only_reference_providers(
    connection: sqlite3.Connection,
) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths(id="zeta"))
    repository.add(_smiths())
    repository.add(Library(id="attic", name="Attic", provider="local"))

    assert [library.id for library in repository.reference_libraries()] == ["smiths", "zeta"]


def test_set_status_records_outcome(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths(status="ok", status_detail=None, throttled_until=None))
    until = datetime(2026, 12, 6, 13, 0, 0)

    assert repository.set_status("smiths", "throttled", "rate-limited", until)
    library = repository.get("smiths")
    assert library is not None
    assert (library.status, library.status_detail, library.throttled_until) == (
        "throttled",
        "rate-limited",
        until,
    )

    assert repository.set_status("smiths", "ok")
    library = repository.get("smiths")
    assert library is not None
    assert (library.status, library.status_detail, library.throttled_until) == ("ok", None, None)
    assert library.link_token_enc == "AQ==synthetic-ciphertext"  # noqa: S105 - synthetic


def test_set_status_unknown_library_returns_false(connection: sqlite3.Connection) -> None:
    assert not LibraryRepository(connection).set_status("nobody", "ok")


@pytest.mark.parametrize(
    ("detail", "accepted"),
    [("anomaly", True), ("anomaly-accepted", False), (None, False), ("resolve failed", False)],
)
def test_accept_sync_only_accepts_held_anomaly(
    connection: sqlite3.Connection, detail: str | None, accepted: bool
) -> None:
    repository = LibraryRepository(connection)
    repository.add(_smiths(status_detail=detail))

    assert repository.accept_sync("smiths") is accepted
    library = repository.get("smiths")
    assert library is not None
    assert library.status_detail == ("anomaly-accepted" if accepted else detail)


def test_accept_sync_unknown_library_returns_false(connection: sqlite3.Connection) -> None:
    assert not LibraryRepository(connection).accept_sync("nobody")


# --- add_reference_with_display (AD3a) ----------------------------------------------------


ALBUM_LINK_ENC = "AQ==synthetic"


def _album(library_id: str = "jones") -> Library:
    return Library(id=library_id, name="Jones", provider="ss", link_token_enc=ALBUM_LINK_ENC)


def _rows(connection: sqlite3.Connection) -> tuple[list[str], list[str]]:
    libraries = [row[0] for row in connection.execute("SELECT id FROM libraries ORDER BY id")]
    displays = [row[0] for row in connection.execute("SELECT display_id FROM displays")]
    return libraries, displays


def test_add_reference_with_display_stores_both(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)

    repository.add_reference_with_display(_album(), 2, "porch", "d" * 64, "AQ==display-blob")

    stored = repository.get("jones")
    assert stored is not None
    assert (stored.provider, stored.link_token_enc, stored.status) == ("ss", "AQ==synthetic", "ok")
    row = connection.execute(
        "SELECT library_id, token_sha256, token_ciphertext FROM displays WHERE display_id = ?",
        ("porch",),
    ).fetchone()
    assert row == ("jones", "d" * 64, "AQ==display-blob")
    assert not connection.in_transaction


@pytest.mark.parametrize("limit", [0, 1])
def test_add_reference_with_display_refuses_at_cap(
    connection: sqlite3.Connection, limit: int
) -> None:
    repository = LibraryRepository(connection)
    if limit:
        repository.add_reference(_smiths(), limit)
    before = _rows(connection)

    with pytest.raises(LibraryLimitError):
        repository.add_reference_with_display(_album(), limit, "porch", "d" * 64, "blob")

    assert _rows(connection) == before
    assert not connection.in_transaction


def test_add_reference_with_display_existing_library(connection: sqlite3.Connection) -> None:
    repository = LibraryRepository(connection)
    repository.add_reference(_smiths(), 5)

    with pytest.raises(LibraryExistsError):
        repository.add_reference_with_display(_album("smiths"), 5, "porch", "d" * 64, "blob")

    assert _rows(connection) == (["default", "smiths"], [])


def test_add_reference_with_display_taken_display_rolls_back_library(
    connection: sqlite3.Connection,
) -> None:
    repository = LibraryRepository(connection)
    repository.add_reference(_smiths(), 5)
    DisplayRepository(connection).add("porch", "smiths", "a" * 64)

    with pytest.raises(DisplayExistsError) as caught:
        repository.add_reference_with_display(_album(), 5, "porch", "d" * 64, "blob")

    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert _rows(connection) == (["default", "smiths"], ["porch"])
    assert not connection.in_transaction


def test_add_reference_with_display_db_error_rolls_back_library(
    connection: sqlite3.Connection,
) -> None:
    connection.executescript("""
        CREATE TRIGGER fail_display_insert BEFORE INSERT ON displays
        BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;
        """)
    repository = LibraryRepository(connection)

    with pytest.raises(sqlite3.Error):
        repository.add_reference_with_display(_album(), 5, "porch", "d" * 64, "blob")

    assert _rows(connection) == (["default"], [])
    assert repository.count_reference() == 0
    assert not connection.in_transaction


def test_add_reference_with_display_digest_collision_hides_value(
    connection: sqlite3.Connection,
) -> None:
    repository = LibraryRepository(connection)
    repository.add_reference(_smiths(), 5)
    DisplayRepository(connection).add("porch", "smiths", "d" * 64)

    with pytest.raises(sqlite3.IntegrityError) as caught:
        repository.add_reference_with_display(_album(), 5, "yard", "d" * 64, "blob")

    assert "d" * 64 not in str(caught.value)
    assert _rows(connection) == (["default", "smiths"], ["porch"])


def test_add_reference_with_display_refuses_local(connection: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="reference libraries only"):
        LibraryRepository(connection).add_reference_with_display(
            Library(id="mine", name="Mine", provider="local"), 5, "porch", "d" * 64, "blob"
        )
