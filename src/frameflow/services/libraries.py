"""Reference libraries: the add checks and Add album (ADR-0014, ADR-0015).

Shared by `frameflow admin library add` and the /admin Add album page, so both refuse the
same input with the same words. Every LibraryError message is safe to show: it names IDs
and rules only, never a link, token, key or ciphertext.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from frameflow.config.loader import DISPLAY_ID_PATTERN
from frameflow.domain import Library, is_valid_library_id
from frameflow.security import LinkCipher, LinkFormatError, ShareLink, parse_share_link
from frameflow.services.displays import (
    DisplayError,
    check_display_id_free,
    new_display_secret,
    table_id_used,
)
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayExistsError,
    LibraryExistsError,
    LibraryLimitError,
    LibraryRepository,
)

MAX_NAME_LENGTH = 100
LIBRARY_ID_RULE = "library id must be 1-32 characters from a-z, 0-9 and '-'"
DEFAULT_EXISTS = "the default library already exists and is local"
NAME_RULE = f"must be 1-{MAX_NAME_LENGTH} printable characters"
DISPLAY_ID_RULE = "display id must be 1-64 letters, numbers, - and _"


class LibraryError(Exception):
    """An add was refused. The message is safe to show. usage marks bad input (CLI exit 2)."""

    def __init__(self, message: str, *, usage: bool = False) -> None:
        super().__init__(message)
        self.usage = usage


def check_library_id(value: str) -> str:
    """Return a valid new reference library ID, or raise LibraryError (usage)."""

    if not is_valid_library_id(value):
        raise LibraryError(LIBRARY_ID_RULE, usage=True)
    if value == DEFAULT_LIBRARY_ID:
        raise LibraryError(DEFAULT_EXISTS, usage=True)
    return value


def check_name(value: str) -> str:
    """Return the stripped name. Raises LibraryError (usage) with NAME_RULE, which callers
    prefix with their field's name."""

    name = value.strip()
    if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
        raise LibraryError(NAME_RULE, usage=True)
    return name


def check_can_add(repository: LibraryRepository, library_id: str, limit: int) -> None:
    """Refuse an ID already stored or a full cap. Cheap, before any link is read; the insert
    repeats both inside its transaction."""

    if repository.get(library_id) is not None:
        raise LibraryError(f"library '{library_id}' already exists")
    count = repository.count_reference()
    if count >= limit:
        raise LibraryError(str(LibraryLimitError(count, limit)))


def parse_link(text: str) -> ShareLink:
    """Parse a shared album link. Raises LibraryError (usage) with a text that never quotes it."""

    try:
        return parse_share_link(text)
    except LinkFormatError as exc:
        raise LibraryError(str(exc), usage=True) from None


def new_reference_library(
    cipher: LinkCipher, library_id: str, name: str, link: ShareLink
) -> Library:
    """The library row to store: provider from the link, the token encrypted with AAD id."""

    return Library(
        id=library_id,
        name=name,
        provider=link.provider,
        link_token_enc=cipher.encrypt(library_id, link.token),
    )


@dataclass(frozen=True)
class AddedAlbum:
    """A stored library and its first display's token (shown once, on the URL page)."""

    library: Library
    display_id: str
    token: str = field(repr=False)


def check_album_form(library_id: str, name: str, display_id: str) -> tuple[str, str, str]:
    """The Add album field checks that need no database or key: (library_id, name, display_id)."""

    check_library_id(library_id)
    stripped = check_name(name)
    if DISPLAY_ID_PATTERN.fullmatch(display_id) is None:
        raise LibraryError(DISPLAY_ID_RULE, usage=True)
    return library_id, stripped, display_id


def add_album(
    connection: sqlite3.Connection,
    cipher: LinkCipher,
    *,
    library_id: str,
    name: str,
    link_text: str,
    display_id: str,
    limit: int,
    env_tokens: dict[str, str],
    admin_token: str | None,
    remember: Callable[[str], None] | None = None,
) -> AddedAlbum:
    """Add a reference library and its first display; return the display token.

    Read-only checks first (fields, ID free, cap, display ID free), then the link is parsed,
    so a typo never costs a pasted link. The only write is one transaction that stores the
    library and the display together, so nothing is half-created. The token is returned only
    after the commit. Raises LibraryError or DisplayError (both safe to show), or
    sqlite3.Error.
    """

    library_id, name, display_id = check_album_form(library_id, name, display_id)
    repository = LibraryRepository(connection)
    check_can_add(repository, library_id, limit)
    check_display_id_free(connection, display_id, env_tokens)
    library = new_reference_library(cipher, library_id, name, parse_link(link_text))
    secret = new_display_secret(
        cipher, display_id, env_tokens=env_tokens, admin_token=admin_token, remember=remember
    )
    try:
        repository.add_reference_with_display(
            library, limit, display_id, secret.digest, secret.ciphertext
        )
    except LibraryExistsError:
        raise LibraryError(f"library '{library_id}' already exists") from None
    except LibraryLimitError as exc:
        raise LibraryError(str(exc)) from None
    except DisplayExistsError:
        raise DisplayError(table_id_used(display_id)) from None
    return AddedAlbum(library=library, display_id=display_id, token=secret.token)
