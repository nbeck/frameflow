"""`frameflow admin display …`: add, list and remove reference-library displays (ADR-0014).

A display token is generated here, printed once after the row is committed, and never stored:
the displays table keeps only its SHA-256. Displays of the default library are configured in
FRAMEFLOW_DISPLAY_TOKENS and are never written here.
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import sys
from typing import Any

from frameflow.config import admin_token, parse_display_tokens
from frameflow.config.loader import DISPLAY_ID_PATTERN
from frameflow.domain import is_valid_library_id
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayExistsError,
    DisplayRepository,
    LibraryRepository,
    NoSuchLibraryError,
)

from .main import EXIT_OK, EXIT_USAGE, CliError, Context

_ID_RULE = "display id must be 1-64 characters from A-Z, a-z, 0-9, '-' and '_'"
TOKEN_BYTES = 32
_MAX_TOKEN_ATTEMPTS = 5


def register(groups: Any) -> None:
    """Add the `display` command group to the admin parser."""

    group = groups.add_parser("display", help="manage reference-library displays")
    commands = group.add_subparsers(dest="command", required=True, metavar="{add,list,remove}")

    add_parser = commands.add_parser("add", help="add a display and print its token once")
    add_parser.add_argument("display_id", help="1-64 of A-Z, a-z, 0-9, '-', '_'")
    add_parser.add_argument("--library", required=True, help="reference library id")
    add_parser.set_defaults(handler=add)

    list_parser = commands.add_parser("list", help="list displays (never shows tokens)")
    list_parser.set_defaults(handler=list_displays)

    remove_parser = commands.add_parser("remove", help="remove a display; its token stops working")
    remove_parser.add_argument("display_id")
    remove_parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    remove_parser.set_defaults(handler=remove)


def add(args: argparse.Namespace, context: Context) -> int:
    display_id = _display_id(args.display_id)
    library_id = args.library
    if library_id == DEFAULT_LIBRARY_ID:
        raise CliError(
            "displays for the default library are configured in FRAMEFLOW_DISPLAY_TOKENS",
            EXIT_USAGE,
        )
    if not is_valid_library_id(library_id):
        raise CliError("library id must be 1-32 characters from a-z, 0-9 and '-'", EXIT_USAGE)

    env_tokens = parse_display_tokens(context.settings)
    connection = context.connection()
    if LibraryRepository(connection).get(library_id) is None:
        raise CliError(f"no library '{library_id}'")
    if display_id in env_tokens:
        raise CliError(f"display_id '{display_id}' is already used (FRAMEFLOW_DISPLAY_TOKENS)")
    repository = DisplayRepository(connection)
    if repository.get(display_id) is not None:
        raise CliError(f"display_id '{display_id}' is already used (displays table)")

    token, digest = _new_token(context, env_tokens)
    try:
        repository.add(display_id, library_id, digest)
    except DisplayExistsError:
        raise CliError(f"display_id '{display_id}' is already used (displays table)") from None
    except NoSuchLibraryError:
        raise CliError(f"no library '{library_id}'") from None

    # Printed only after the commit, so a failure never shows a token that does not work.
    print(f"added display {display_id} for library {library_id}")
    print(f"token (shown once; store it now): {token}")
    print(f"display URL: https://<your-host>/displays/{display_id}/photo.jpg?token=<token above>")
    return EXIT_OK


def list_displays(args: argparse.Namespace, context: Context) -> int:
    """List table displays: ID, LIBRARY, CREATED. Never the token or its digest."""

    rows = [("ID", "LIBRARY", "CREATED")]
    for display in DisplayRepository(context.connection()).list():
        rows.append((display.display_id, display.library_id, display.created_at))
    widths = [max(len(row[column]) for row in rows) for column in range(2)]
    for row in rows:
        print(f"{row[0].ljust(widths[0])}  {row[1].ljust(widths[1])}  {row[2]}".rstrip())
    return EXIT_OK


def remove(args: argparse.Namespace, context: Context) -> int:
    display_id = _display_id(args.display_id)
    if display_id in parse_display_tokens(context.settings):
        raise CliError(
            f"display '{display_id}' is configured in FRAMEFLOW_DISPLAY_TOKENS; "
            "edit frameflow.env to remove it"
        )
    repository = DisplayRepository(context.connection())
    display = repository.get(display_id)
    if display is None:
        raise CliError(f"no display '{display_id}'")

    if not args.yes:
        if not sys.stdin.isatty():
            raise CliError(
                "refusing to remove without --yes when stdin is not a terminal", EXIT_USAGE
            )
        print(
            f"This removes display {display_id} (library {display.library_id}). "
            "Its token stops working on the next request."
        )
        try:
            answer = input("Type the display id to confirm: ")
        except EOFError:
            answer = ""
        if answer.strip() != display_id:
            raise CliError("not removed")

    if not repository.remove(display_id):
        raise CliError(f"no display '{display_id}'")
    print(f"removed display {display_id}")
    return EXIT_OK


def _display_id(value: str) -> str:
    if not DISPLAY_ID_PATTERN.match(value):
        raise CliError(_ID_RULE, EXIT_USAGE)
    return value


def _new_token(context: Context, env_tokens: dict[str, str]) -> tuple[str, str]:
    """Return a fresh token and its SHA-256 hex digest, never equal to a configured token."""

    taken = set(env_tokens.values())
    admin = admin_token(context.settings)
    if admin is not None:
        taken.add(admin)
    for _ in range(_MAX_TOKEN_ATTEMPTS):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if token not in taken:
            context.secrets.append(token)
            return token, hashlib.sha256(token.encode()).hexdigest()
    raise CliError("could not generate a unique token; try again")
