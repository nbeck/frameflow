"""`frameflow admin library …`: add, list, set-link, accept-sync and remove reference libraries.

See ADR-0014; accept-sync is the anomaly guard's override (ADR-0013, RM5b).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frameflow.domain import Library, is_valid_library_id
from frameflow.security import ShareLink
from frameflow.services.libraries import (
    DEFAULT_EXISTS,
    DEFAULT_NOT_REMOVABLE,
    LIBRARY_ID_RULE,
    LibraryError,
    accept_held_sync,
    cache_directories,
    check_can_add,
    check_name,
    existing_library,
    new_reference_library,
    parse_link,
    relink_target,
    remove_library,
    replace_link,
)
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    LibraryExistsError,
    LibraryLimitError,
    LibraryRepository,
)

from .main import EXIT_OK, EXIT_USAGE, CliError, Context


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
        raise CliError(DEFAULT_EXISTS, EXIT_USAGE)
    name = _name(args.name)
    limit = context.settings.max_reference_libraries
    cipher = context.cipher()
    repository = LibraryRepository(context.connection())

    # Cheap checks first, so nobody pastes a link only to be refused. add_reference repeats
    # both inside its transaction.
    try:
        check_can_add(repository, slug, limit)
    except LibraryError as exc:
        raise CliError(str(exc)) from None

    link = _parse(context)
    library = new_reference_library(cipher, slug, name, link)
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
    try:
        library = relink_target(repository, slug)
        link = _parse(context)
        replace_link(repository, cipher, library, link)
    except LibraryError as exc:
        raise CliError(str(exc), EXIT_USAGE if exc.usage else 1) from None
    updated = _existing(repository, slug)
    print(f"updated link for {slug}: {link_summary(updated)}")
    return EXIT_OK


def accept_sync(args: argparse.Namespace, context: Context) -> int:
    slug = _slug(args.slug)
    try:
        accept_held_sync(LibraryRepository(context.connection()), slug)
    except LibraryError as exc:
        raise CliError(str(exc)) from None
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
        raise CliError(DEFAULT_NOT_REMOVABLE, EXIT_USAGE)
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

    try:
        result = remove_library(repository, generated, slug)
    except LibraryError as exc:
        raise CliError(str(exc)) from None
    counts, failed = result.counts, result.cache_left
    cache = "cache removed" if result.cache_removed else "no cache directory"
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


def _slug(value: str) -> str:
    if not is_valid_library_id(value):
        raise CliError(LIBRARY_ID_RULE, EXIT_USAGE)
    return value


def _name(value: str) -> str:
    try:
        return check_name(value)
    except LibraryError as exc:
        raise CliError(f"--name {exc}", EXIT_USAGE) from None


def _existing(repository: LibraryRepository, slug: str) -> Library:
    try:
        return existing_library(repository, slug)
    except LibraryError as exc:
        raise CliError(str(exc)) from None


def _parse(context: Context) -> ShareLink:
    try:
        link = parse_link(context.read_link())
    except LibraryError as exc:
        raise CliError(str(exc), EXIT_USAGE) from None
    context.secrets.append(link.token)
    return link


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _iso_utc(value: datetime) -> str:
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
