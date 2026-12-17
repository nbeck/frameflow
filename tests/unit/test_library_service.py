"""services/libraries.py: the shared add checks and Add album (AD3a). Synthetic links only."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from frameflow.security import LinkCipher
from frameflow.services.displays import (
    DisplayError,
    TokenGenerationError,
    check_display_id_free,
    new_display_secret,
    token_digest,
)
from frameflow.services.libraries import (
    DEFAULT_EXISTS,
    DISPLAY_ID_RULE,
    LIBRARY_ID_RULE,
    NAME_RULE,
    LibraryError,
    add_album,
    check_library_id,
    check_name,
    parse_link,
)
from frameflow.storage import DisplayRepository, LibraryRepository, initialize_database

pytestmark = pytest.mark.unit

KEY = b"KEYSYNTH" * 4
# Same shapes as tests/unit/test_share_link.py.
CK_TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
CK_LINK = f"https://photos.icloud.com/shared/album/{CK_TOKEN}"
SS_TOKEN = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
ENV = {"kitchen": "env-kitchen-token-" + "k" * 32}


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = initialize_database(tmp_path / "frameflow.db")
    yield connection
    connection.close()


def _add(connection: sqlite3.Connection, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "library_id": "jones",
        "name": " Jones Family ",
        "link_text": CK_LINK,
        "display_id": "porch",
        "limit": 3,
        "env_tokens": ENV,
        "admin_token": None,
    }
    values.update(overrides)
    return add_album(connection, LinkCipher(KEY), **values)


def _counts(connection: sqlite3.Connection) -> tuple[int, int]:
    libraries = connection.execute("SELECT COUNT(*) FROM libraries").fetchone()[0]
    displays = connection.execute("SELECT COUNT(*) FROM displays").fetchone()[0]
    return libraries, displays


@pytest.mark.parametrize(
    ("link", "provider", "token"), [(CK_LINK, "ck", CK_TOKEN), (SS_LINK, "ss", SS_TOKEN)]
)
def test_add_album_stores_library_and_display(
    connection: sqlite3.Connection, link: str, provider: str, token: str
) -> None:
    added = _add(connection, link_text=link)

    library = LibraryRepository(connection).get("jones")
    display = DisplayRepository(connection).get("porch")
    assert library is not None and display is not None
    assert (library.name, library.provider, library.status) == ("Jones Family", provider, "ok")
    assert library.link_token_enc is not None
    assert LinkCipher(KEY).decrypt("jones", library.link_token_enc) == token
    assert display.library_id == "jones"
    assert display.token_sha256 == token_digest(added.token)
    assert display.token_ciphertext is not None
    assert LinkCipher(KEY).decrypt_display_token("porch", display.token_ciphertext) == added.token
    assert token not in repr(added) and added.token not in repr(added)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"library_id": "Bad_ID"}, LIBRARY_ID_RULE),
        ({"library_id": "default"}, DEFAULT_EXISTS),
        ({"name": "   "}, NAME_RULE),
        ({"name": "x" * 101}, NAME_RULE),
        ({"name": "tab\there"}, NAME_RULE),
        ({"display_id": "no spaces"}, DISPLAY_ID_RULE),
        ({"display_id": "x" * 65}, DISPLAY_ID_RULE),
        ({"limit": 0}, "reference library limit reached (0 of 0)"),
        ({"link_text": "https://example.test/album"}, "not a supported iCloud shared album link"),
        ({"link_text": f"http://photos.icloud.com/shared/album/{CK_TOKEN}"}, "not a supported"),
        ({"link_text": f"{CK_LINK}?x=1"}, "not a supported"),
        ({"link_text": "https://www.icloud.com/sharedalbum/#"}, "older iCloud shared album link"),
    ],
)
def test_add_album_refusals_write_nothing(
    connection: sqlite3.Connection, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(LibraryError, match=message.replace("(", r"\(").replace(")", r"\)")):
        _add(connection, **overrides)

    assert _counts(connection) == (1, 0)


def test_add_album_checks_ids_before_the_link(connection: sqlite3.Connection) -> None:
    _add(connection)

    with pytest.raises(LibraryError, match="library 'jones' already exists"):
        _add(connection, display_id="yard", link_text="not a link")
    with pytest.raises(DisplayError, match=r"display_id 'porch' is already used \(displays"):
        _add(connection, library_id="smiths", link_text="not a link")
    with pytest.raises(DisplayError, match="FRAMEFLOW_DISPLAY_TOKENS"):
        _add(connection, library_id="smiths", display_id="kitchen", link_text="not a link")
    assert _counts(connection) == (2, 1)


def test_add_album_cap_counts_reference_libraries(connection: sqlite3.Connection) -> None:
    _add(connection, limit=1)

    with pytest.raises(LibraryError, match=r"limit reached \(1 of 1\)"):
        _add(connection, library_id="smiths", display_id="yard", limit=1)
    assert _counts(connection) == (2, 1)


def test_add_album_race_on_display_rolls_back_library(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A display added between the check and the insert (the CLI, meanwhile) refuses the
    whole add; the library is not stored."""

    connection.execute("INSERT INTO libraries (id, name, provider) VALUES ('smiths', 's', 'ck')")
    connection.commit()
    DisplayRepository(connection).add("porch", "smiths", "a" * 64)
    monkeypatch.setattr("frameflow.services.libraries.check_display_id_free", lambda *a: None)

    with pytest.raises(DisplayError, match="'porch' is already used"):
        _add(connection)
    assert LibraryRepository(connection).get("jones") is None


def test_add_album_token_differs_from_configured_tokens(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "frameflow.services.displays.secrets.token_urlsafe", lambda _n: ENV["kitchen"]
    )

    with pytest.raises(TokenGenerationError):
        _add(connection)
    assert _counts(connection) == (1, 0)


def test_new_display_secret_writes_nothing(connection: sqlite3.Connection) -> None:
    admin = "admin-token-" + "a" * 32
    secret = new_display_secret(LinkCipher(KEY), "porch", env_tokens=ENV, admin_token=admin)

    assert secret.token not in (admin, *ENV.values())
    assert secret.digest == token_digest(secret.token)
    assert LinkCipher(KEY).decrypt_display_token("porch", secret.ciphertext) == secret.token
    assert secret.token not in repr(secret) and secret.ciphertext not in repr(secret)
    assert _counts(connection) == (1, 0)


def test_check_display_id_free(connection: sqlite3.Connection) -> None:
    check_display_id_free(connection, "porch", ENV)
    with pytest.raises(DisplayError, match="FRAMEFLOW_DISPLAY_TOKENS"):
        check_display_id_free(connection, "kitchen", ENV)


def test_shared_checks() -> None:
    assert check_library_id("smith-family") == "smith-family"
    assert check_name("  Smith  ") == "Smith"
    assert parse_link(SS_LINK).provider == "ss"
    with pytest.raises(LibraryError) as caught:
        parse_link(f"https://photos.icloud.com/shared/album/{CK_TOKEN} x")
    assert caught.value.usage and CK_TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
