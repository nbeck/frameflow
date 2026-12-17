"""Table displays: token generation, add and remove (ADR-0014, ADR-0015).

Shared by `frameflow admin display` and, later, the operator page. A display token is made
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

from frameflow.security import LinkCipher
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


def new_token(taken: Collection[str]) -> str:
    """Return a fresh display token, never equal to a configured one (env displays, admin).

    Raises DisplayError if a unique token cannot be made.
    """

    for _ in range(_MAX_TOKEN_ATTEMPTS):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if token not in taken:
            return token
    raise DisplayError("could not generate a unique token; try again")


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
    if display_id in env_tokens:
        raise DisplayError(f"display_id '{display_id}' is already used (FRAMEFLOW_DISPLAY_TOKENS)")
    repository = DisplayRepository(connection)
    if repository.get(display_id) is not None:
        raise DisplayError(f"display_id '{display_id}' is already used (displays table)")

    taken = set(env_tokens.values())
    if admin_token is not None:
        taken.add(admin_token)
    token = new_token(taken)
    if remember is not None:
        remember(token)
    ciphertext = cipher.encrypt_display_token(display_id, token)
    try:
        repository.add(display_id, library_id, token_digest(token), ciphertext)
    except DisplayExistsError:
        raise DisplayError(f"display_id '{display_id}' is already used (displays table)") from None
    except NoSuchLibraryError:
        raise DisplayError(f"no library '{library_id}'") from None
    return token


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
        raise DisplayError(f"no display '{display_id}'")
    return display


def remove_display(connection: sqlite3.Connection, display_id: str) -> None:
    """Remove a table display; its token and stored URL go with the row.

    Raises DisplayError if it was removed meanwhile.
    """

    if not DisplayRepository(connection).remove(display_id):
        raise DisplayError(f"no display '{display_id}'")
