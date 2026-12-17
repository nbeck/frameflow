"""Table displays: token generation, add and remove (ADR-0014, ADR-0015).

Shared by `frameflow admin display` and the /admin display actions. A display token is made
here, stored as its SHA-256 digest (what authenticates the display) and encrypted under
FRAMEFLOW_LINK_KEY with AAD `display:<display_id>` (so the URL can be shown again). The
plaintext token is returned to the caller only after the row is committed. Every error
message is safe to show: it names IDs only, never a token, digest or ciphertext.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from frameflow.security import LinkCipher
from frameflow.security.link_crypto import LinkCryptoError
from frameflow.storage import (
    DisplayExistsError,
    DisplayRepository,
    DisplayRow,
    LibraryRepository,
    NoSuchLibraryError,
)

TOKEN_BYTES = 32
_MAX_TOKEN_ATTEMPTS = 5


class DisplayError(Exception):
    """A display action was refused. The message names IDs only and is safe to show."""


class NoSuchDisplayError(DisplayError):
    """The display is not in the table (never added, or removed meanwhile)."""


class StoredUrlUnreadableError(DisplayError):
    """The stored URL blob could not be decrypted with FRAMEFLOW_LINK_KEY."""


class TokenGenerationError(DisplayError):
    """No token unequal to every configured one could be made (practically never)."""


def new_token(taken: Collection[str]) -> str:
    """Return a fresh display token, never equal to a configured one (env displays, admin).

    Raises DisplayError if a unique token cannot be made.
    """

    for _ in range(_MAX_TOKEN_ATTEMPTS):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if token not in taken:
            return token
    raise TokenGenerationError("could not generate a unique token; try again")


def token_digest(token: str) -> str:
    """Return the SHA-256 hex digest a display authenticates by."""

    return hashlib.sha256(token.encode()).hexdigest()


def add_display(
    connection: sqlite3.Connection,
    cipher: LinkCipher,
    display_id: str,
    library_id: str,
    *,
    env_tokens: dict[str, str],
    admin_token: str | None,
    remember: Callable[[str], None] | None = None,
) -> str:
    """Add a table display for a reference library and return its token.

    The caller has checked the ID formats and that library_id is not the default library.
    Refusals (no library, ID used in FRAMEFLOW_DISPLAY_TOKENS or the table) happen before
    any token exists. Digest and ciphertext are written in one transaction. remember, if
    given, is called with the token as soon as it exists (the CLI's redaction list).
    """

    if LibraryRepository(connection).get(library_id) is None:
        raise DisplayError(f"no library '{library_id}'")
    check_display_id_free(connection, display_id, env_tokens)
    secret = new_display_secret(
        cipher, display_id, env_tokens=env_tokens, admin_token=admin_token, remember=remember
    )
    try:
        DisplayRepository(connection).add(display_id, library_id, secret.digest, secret.ciphertext)
    except DisplayExistsError:
        raise DisplayError(table_id_used(display_id)) from None
    except NoSuchLibraryError:
        raise DisplayError(f"no library '{library_id}'") from None
    return secret.token


def table_id_used(display_id: str) -> str:
    """The refusal text for a display ID already in the displays table."""

    return f"display_id '{display_id}' is already used (displays table)"


def check_display_id_free(
    connection: sqlite3.Connection, display_id: str, env_tokens: Collection[str]
) -> None:
    """Raise DisplayError if display_id is in FRAMEFLOW_DISPLAY_TOKENS or the displays table."""

    if display_id in env_tokens:
        raise DisplayError(f"display_id '{display_id}' is already used (FRAMEFLOW_DISPLAY_TOKENS)")
    if DisplayRepository(connection).get(display_id) is not None:
        raise DisplayError(table_id_used(display_id))


@dataclass(frozen=True)
class DisplaySecret:
    """A new display token with its digest and stored ciphertext. Kept out of repr."""

    token: str = field(repr=False)
    digest: str = field(repr=False)
    ciphertext: str = field(repr=False)


def new_display_secret(
    cipher: LinkCipher,
    display_id: str,
    *,
    env_tokens: dict[str, str],
    admin_token: str | None,
    remember: Callable[[str], None] | None = None,
) -> DisplaySecret:
    """Make a display token unequal to every configured one, its digest and its ciphertext.

    Writes nothing, so it can run before the display's library exists (Add album). The
    ciphertext uses AAD `display:<display_id>`. Raises TokenGenerationError.
    """

    taken = set(env_tokens.values())
    if admin_token is not None:
        taken.add(admin_token)
    token = new_token(taken)
    if remember is not None:
        remember(token)
    return DisplaySecret(
        token=token,
        digest=token_digest(token),
        ciphertext=cipher.encrypt_display_token(display_id, token),
    )


def table_display(
    connection: sqlite3.Connection, display_id: str, env_display_ids: Collection[str]
) -> DisplayRow:
    """Return the table display with this ID.

    Raises DisplayError for an env display (edited in frameflow.env, never here) or an
    unknown ID.
    """

    if display_id in env_display_ids:
        raise DisplayError(
            f"display '{display_id}' is configured in FRAMEFLOW_DISPLAY_TOKENS; "
            "edit frameflow.env to remove it"
        )
    display = DisplayRepository(connection).get(display_id)
    if display is None:
        raise NoSuchDisplayError(f"no display '{display_id}'")
    return display


def display_url(base: str, display_id: str, token: str) -> str:
    """The URL DAKboard fetches: <base>/displays/<id>/photo.jpg?token=<token>.

    display_id matches DISPLAY_ID_PATTERN and token is URL-safe base64, so neither needs
    escaping.
    """

    return f"{base}/displays/{display_id}/photo.jpg?token={token}"


def stored_token(connection: sqlite3.Connection, cipher: LinkCipher, display_id: str) -> str | None:
    """Return the token stored for a table display, or None if none is stored (Show URL).

    Raises NoSuchDisplayError for an unknown ID and StoredUrlUnreadableError if the blob
    cannot be decrypted (wrong key, tampered row, or copied from another display).
    """

    display = DisplayRepository(connection).get(display_id)
    if display is None:
        raise NoSuchDisplayError(f"no display '{display_id}'")
    if display.token_ciphertext is None:
        return None
    try:
        return cipher.decrypt_display_token(display_id, display.token_ciphertext)
    except LinkCryptoError:
        raise StoredUrlUnreadableError(
            f"the stored URL for display '{display_id}' could not be read"
        ) from None


def make_new_url(
    connection: sqlite3.Connection,
    cipher: LinkCipher,
    display_id: str,
    *,
    env_tokens: dict[str, str],
    admin_token: str | None,
) -> str:
    """Give a table display a new token and return it; the old token stops working.

    Digest and ciphertext are replaced in one transaction. env_tokens is read only to keep
    the new token unequal to a configured one. Raises DisplayError for an env display and
    NoSuchDisplayError if the display is unknown or removed meanwhile (nothing is written).
    """

    table_display(connection, display_id, env_tokens)
    taken = set(env_tokens.values())
    if admin_token is not None:
        taken.add(admin_token)
    token = new_token(taken)
    ciphertext = cipher.encrypt_display_token(display_id, token)
    if not DisplayRepository(connection).replace_token(display_id, token_digest(token), ciphertext):
        raise NoSuchDisplayError(f"no display '{display_id}'")
    return token


def remove_display(connection: sqlite3.Connection, display_id: str) -> None:
    """Remove a table display; its token and stored URL go with the row.

    Raises DisplayError if it was removed meanwhile.
    """

    if not DisplayRepository(connection).remove(display_id):
        raise NoSuchDisplayError(f"no display '{display_id}'")
