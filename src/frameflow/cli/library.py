"""`frameflow admin library …`: add, list, set-link, accept-sync and remove reference libraries.

See ADR-0014; accept-sync is the anomaly guard's override (ADR-0013, RM5b).
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frameflow.domain import Library, is_valid_library_id
from frameflow.security import LinkFormatError, ShareLink, parse_share_link
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    LibraryExistsError,
    LibraryLimitError,
    LibraryRepository,
)

from .main import EXIT_OK, EXIT_USAGE, CliError, Context

MAX_NAME_LENGTH = 100


def register(groups: Any) -> None:
    """Add the `library` command group to the admin parser."""

    group = groups.add_parser("library", help="manage photo libraries")
    commands = group.add_subparsers(
        dest="command", required=True, metavar="{add,list,set-link,accept-sync,remove}"
    )

    add_parser = commands.add_parser("add", help="add a reference library (link read from stdin)")
    add_parser.add_argument("slug", help="library id: 1-32 of a-z, 0-9, '-'")
    add_parser.add_argument("--name", required=True, help="display name")
    add_parser.set_defaults(handler=add)

    list_parser = commands.add_parser("list", help="list libraries")
    list_parser.set_defaults(handler=list_libraries)

    set_link_parser = commands.add_parser("set-link", help="replace a library's link (from stdin)")
    set_link_parser.add_argument("slug")
    set_link_parser.set_defaults(handler=set_link)

    accept_parser = commands.add_parser(
        "accept-sync", help="apply a held sync (anomaly) once, at the next poll"
    )
    accept_parser.add_argument("slug")
    accept_parser.set_defaults(handler=accept_sync)

    remove_parser = commands.add_parser("remove", help="remove a library, its photos and displays")
    remove_parser.add_argument("slug")
    remove_parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    remove_parser.set_defaults(handler=remove)


def add(args: argparse.Namespace, context: Context) -> int:
    slug = _slug(args.slug)
    if slug == DEFAULT_LIBRARY_ID:
        raise CliError("the default library already exists and is local", EXIT_USAGE)
    name = _name(args.name)
    limit = context.settings.max_reference_libraries
    cipher = context.cipher()
    repository = LibraryRepository(context.connection())

    # Cheap checks first, so nobody pastes a link only to be refused. add_reference repeats
    # both inside its transaction.
    if repository.get(slug) is not None:
        raise CliError(f"library '{slug}' already exists")
    count = repository.count_reference()
    if count >= limit:
        raise CliError(str(LibraryLimitError(count, limit)))

    link = _parse(context)
    library = Library(
        id=slug, name=name, provider=link.provider, link_token_enc=cipher.encrypt(slug, link.token)
    )
    try:
        repository.add_reference(library, limit)
    except LibraryExistsError:
        raise CliError(f"library '{slug}' already exists") from None
    except LibraryLimitError as exc:
        raise CliError(str(exc)) from None
    print(f"added library {slug} ({library.provider}): {link_summary(library)}")
    return EXIT_OK


def set_link(args: argparse.Namespace, context: Context) -> int:
    slug = _slug(args.slug)
    cipher = context.cipher()
    repository = LibraryRepository(context.connection())
    library = _existing(repository, slug)
    if library.provider == "local":
        raise CliError(f"library '{slug}' is local and has no link")

    link = _parse(context)
    if link.provider != library.provider:
        raise CliError(
            f"that link is for provider {link.provider}; library '{slug}' is {library.provider}"
        )
    if not repository.set_link(slug, cipher.encrypt(slug, link.token)):
        raise CliError(f"no library '{slug}'")
    updated = _existing(repository, slug)
    print(f"updated link for {slug}: {link_summary(updated)}")
    return EXIT_OK


def accept_sync(args: argparse.Namespace, context: Context) -> int:
    slug = _slug(args.slug)
    repository = LibraryRepository(context.connection())
    library = _existing(repository, slug)
    if library.provider == "local":
        raise CliError(f"library '{slug}' is local and is never held")
    if not repository.accept_sync(slug):
        raise CliError(f"library '{slug}' has no held sync; nothing to accept")
    print(f"accepted held sync for {slug}; it applies at the next poll")
    return EXIT_OK


def list_libraries(args: argparse.Namespace, context: Context) -> int:
    repository = LibraryRepository(context.connection())
    counts = repository.available_photo_counts()
    rows = [("ID", "NAME", "PROVIDER", "PHOTOS", "LINK")]
    for library in repository.list():
        rows.append(
            (
                library.id,
                library.name,
                library.provider,
                str(counts.get(library.id, 0)),
                link_summary(library),
            )
        )
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    for row in rows:
        cells = [row[0].ljust(widths[0]), row[1].ljust(widths[1]), row[2].ljust(widths[2])]
        cells.append(row[3].rjust(widths[3]))
        print("  ".join([*cells, row[4]]).rstrip())
    return EXIT_OK


def remove(args: argparse.Namespace, context: Context) -> int:
    slug = _slug(args.slug)
    if slug == DEFAULT_LIBRARY_ID:
        raise CliError("the default library cannot be removed", EXIT_USAGE)
    generated = Path(context.settings.generated_path)
    repository = LibraryRepository(context.connection())
    library = _existing(repository, slug)

    if not args.yes:
        if not sys.stdin.isatty():
            raise CliError(
                "refusing to remove without --yes when stdin is not a terminal", EXIT_USAGE
            )
        photos = repository.photo_counts().get(slug, 0)
        displays = repository.display_count(slug)
        print(
            f"This removes library {slug} ({library.name}): {_plural(photos, 'photo')}, "
            f"{_plural(displays, 'display')} and their display history."
        )
        for path in cache_directories(generated, slug):
            print(f"Cache directory: {path}")
        try:
            answer = input("Type the library id to confirm: ")
        except EOFError:
            answer = ""
        if answer.strip() != slug:
            raise CliError("not removed")

    counts = repository.remove_with_data(slug)
    if counts is None:
        raise CliError(f"no library '{slug}'")
    removed, failed = remove_cache(generated, slug)
    cache = "cache removed" if removed else "no cache directory"
    if failed:
        cache = "cache not fully removed"
    print(
        f"removed library {slug}: {_plural(counts.photos, 'photo')}, "
        f"{_plural(counts.history, 'history row')}, {_plural(counts.displays, 'display')}, {cache}"
    )
    if failed:
        paths = ", ".join(str(path) for path in failed)
        raise CliError(
            f"library rows removed; cache directory could not be fully removed: {paths} "
            "(delete it by hand)"
        )
    return EXIT_OK


def link_summary(library: Library) -> str:
    """One-line link state for output. Never shows the link, and never status_detail (Q6)."""

    if library.provider == "local":
        return "-"
    link = "set" if library.link_token_enc else "missing"
    synced = _iso_utc(library.last_synced_at) if library.last_synced_at else "never"
    return f"link: {link}, last synced {synced}, status {library.status}"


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


def _slug(value: str) -> str:
    if not is_valid_library_id(value):
        raise CliError("library id must be 1-32 characters from a-z, 0-9 and '-'", EXIT_USAGE)
    return value


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > MAX_NAME_LENGTH or not name.isprintable():
        raise CliError(f"--name must be 1-{MAX_NAME_LENGTH} printable characters", EXIT_USAGE)
    return name


def _existing(repository: LibraryRepository, slug: str) -> Library:
    library = repository.get(slug)
    if library is None:
        raise CliError(f"no library '{slug}'")
    return library


def _parse(context: Context) -> ShareLink:
    try:
        link = parse_share_link(context.read_link())
    except LinkFormatError as exc:
        raise CliError(str(exc), EXIT_USAGE) from None
    context.secrets.append(link.token)
    return link


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _iso_utc(value: datetime) -> str:
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
