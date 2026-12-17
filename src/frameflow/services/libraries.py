"""Reference libraries: add, replace link, accept held sync, remove (ADR-0014, ADR-0015).

Shared by `frameflow admin library …` and the /admin library pages, so both refuse the
same input with the same words. Every LibraryError message is safe to show: it names IDs
and rules only, never a link, token, key or ciphertext.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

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
    RemovalCounts,
)

MAX_NAME_LENGTH = 100
LIBRARY_ID_RULE = "library id must be 1-32 characters from a-z, 0-9 and '-'"
DEFAULT_EXISTS = "the default library already exists and is local"
NAME_RULE = f"must be 1-{MAX_NAME_LENGTH} printable characters"
DISPLAY_ID_RULE = "display id must be 1-64 letters, numbers, - and _"
DEFAULT_NOT_REMOVABLE = "the default library cannot be removed"


class LibraryError(Exception):
    """An add was refused. The message is safe to show. usage marks bad input (CLI exit 2)."""

    def __init__(self, message: str, *, usage: bool = False) -> None:
        super().__init__(message)
        self.usage = usage


class NoSuchLibraryError(LibraryError):
    """No library with that ID (or it was removed meanwhile)."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"no library '{library_id}'")


class LocalLibraryError(LibraryError):
    """The action needs a reference library; this one is local."""


class ProviderMismatchError(LibraryError):
    """A replacement link of the other form (Q5: refused; add a new library instead)."""

    def __init__(self, library_id: str, link_provider: str, library_provider: str) -> None:
        super().__init__(
            f"that link is for provider {link_provider}; "
            f"library '{library_id}' is {library_provider}"
        )
        self.link_provider = link_provider
        self.library_provider = library_provider


class NotHeldError(LibraryError):
    """Accept held sync on a library with no held sync."""

    def __init__(self, library_id: str) -> None:
        super().__init__(f"library '{library_id}' has no held sync; nothing to accept")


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


def existing_library(repository: LibraryRepository, library_id: str) -> Library:
    """The stored library, or NoSuchLibraryError."""

    library = repository.get(library_id)
    if library is None:
        raise NoSuchLibraryError(library_id)
    return library


def relink_target(repository: LibraryRepository, library_id: str) -> Library:
    """The reference library whose link may be replaced. Checked before the link is read."""

    library = existing_library(repository, library_id)
    if library.provider == "local":
        raise LocalLibraryError(f"library '{library_id}' is local and has no link")
    return library


def replace_link(
    repository: LibraryRepository, cipher: LinkCipher, library: Library, link: ShareLink
) -> None:
    """Store a new link for a reference library (same form only, Q5).

    set_link resets the sync state, so the next poll relists the album; photos, history,
    displays and caches stay until that poll. Raises ProviderMismatchError, or
    NoSuchLibraryError if the library was removed meanwhile.
    """

    if link.provider != library.provider:
        raise ProviderMismatchError(library.id, link.provider, library.provider)
    if not repository.set_link(library.id, cipher.encrypt(library.id, link.token)):
        raise NoSuchLibraryError(library.id)


def accept_held_sync(repository: LibraryRepository, library_id: str) -> None:
    """Let the next poll apply a held (anomaly) sync once (ADR-0013). Nothing changes now.

    Raises NoSuchLibraryError, LocalLibraryError, or NotHeldError when nothing is held.
    """

    library = existing_library(repository, library_id)
    if library.provider == "local":
        raise LocalLibraryError(f"library '{library_id}' is local and is never held")
    if not repository.accept_sync(library_id):
        raise NotHeldError(library_id)


@dataclass(frozen=True)
class RemovedLibrary:
    """What a removal deleted, and any cache directories it could not delete."""

    counts: RemovalCounts
    cache_removed: bool
    cache_left: list[Path]


def remove_library(
    repository: LibraryRepository, generated: Path, library_id: str
) -> RemovedLibrary:
    """Remove a library with its photos, history and displays (one transaction), then its
    display cache directories. Rows stay removed even when a directory cannot be deleted.

    Raises LibraryError (usage) for the default library, NoSuchLibraryError, or sqlite3.Error.
    """

    if library_id == DEFAULT_LIBRARY_ID:
        raise LibraryError(DEFAULT_NOT_REMOVABLE, usage=True)
    counts = repository.remove_with_data(library_id)
    if counts is None:
        raise NoSuchLibraryError(library_id)
    removed, left = remove_cache(generated, library_id)
    return RemovedLibrary(counts=counts, cache_removed=removed, cache_left=left)


def cache_directories(generated: Path, slug: str) -> list[Path]:
    """Return this library's display cache directories under every recipe directory.

    A candidate is kept only if it is a real directory (not a symlink) whose resolved path is
    exactly <generated>/display/<recipe>/<slug>, so nothing outside the cache is ever named.
    """

    root = (generated / "display").resolve(strict=False)
    if not root.is_dir():
        return []
    found = []
    for recipe in sorted(root.iterdir()):
        candidate = recipe / slug
        if candidate.is_symlink() or not candidate.is_dir():
            continue
        resolved = candidate.resolve(strict=True)
        if resolved.parent.parent == root and resolved.name == slug:
            found.append(resolved)
    return found


def remove_cache(generated: Path, slug: str) -> tuple[bool, list[Path]]:
    """Delete the library's cache directories. Returns (any removed, directories left behind)."""

    removed = False
    failed: list[Path] = []
    for directory in cache_directories(generated, slug):
        errors: list[str] = []

        def record(
            _function: object, path: str, _exc: BaseException, errors: list[str] = errors
        ) -> None:
            errors.append(path)

        shutil.rmtree(directory, onexc=record)
        if errors or directory.exists():
            failed.append(directory)
        else:
            removed = True
    return removed, failed
