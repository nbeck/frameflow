"""services/displays.py and stored_key_version (ADR-0015, AD2a). Synthetic tokens only."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from frameflow.security import LinkCipher
from frameflow.security.link_crypto import KEY_VERSION
from frameflow.security.stored_links import stored_key_version
from frameflow.services.displays import DisplayError, add_display, token_digest
from frameflow.storage import (
    DisplayExistsError,
    DisplayRepository,
    NoSuchLibraryError,
    initialize_database,
)

pytestmark = pytest.mark.unit

KEY = b"KEYSYNTH" * 4


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    connection.execute("INSERT INTO libraries (id, name, provider) VALUES ('smiths', 's', 'ck')")
    connection.commit()
    yield connection
    connection.close()


def _add(connection: sqlite3.Connection, cipher: LinkCipher | None = None) -> str:
    return add_display(
        connection,
        cipher or LinkCipher(KEY),
        "smiths-kitchen",
        "smiths",
        env_tokens={},
        admin_token=None,
    )


def test_add_display_stores_digest_and_ciphertext(connection: sqlite3.Connection) -> None:
    token = _add(connection)

    row = DisplayRepository(connection).get("smiths-kitchen")
    assert row is not None and row.token_ciphertext is not None
    assert row.token_sha256 == token_digest(token)
    assert LinkCipher(KEY).decrypt_display_token("smiths-kitchen", row.token_ciphertext) == token


@pytest.mark.parametrize(
    ("error", "message"),
    [
        pytest.param(
            DisplayExistsError("smiths-kitchen"),
            "display_id 'smiths-kitchen' is already used (displays table)",
            id="added-meanwhile",
        ),
        pytest.param(NoSuchLibraryError("smiths"), "no library 'smiths'", id="library-removed"),
    ],
)
def test_add_display_reports_a_race_with_ids_only(
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    message: str,
) -> None:
    def racing(*_args: object) -> None:
        raise error

    monkeypatch.setattr(DisplayRepository, "add", racing)

    with pytest.raises(DisplayError) as info:
        _add(connection)

    assert str(info.value) == message
    assert info.value.__cause__ is None


def test_stored_key_version_with_nothing_stored(connection: sqlite3.Connection) -> None:
    assert stored_key_version(connection) == KEY_VERSION


def test_stored_key_version_reads_display_urls_and_skips_unreadable_blobs(
    connection: sqlite3.Connection,
) -> None:
    _add(connection, LinkCipher(KEY, 2))
    repository = DisplayRepository(connection)
    repository.add("broken", "smiths", "b" * 64, "not base64!")

    assert stored_key_version(connection) == 2
