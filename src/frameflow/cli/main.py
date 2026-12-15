"""Entry point for `frameflow admin …`: parsing, exit codes, input and the error guard.

The CLI prints and never logs. Every error goes to stderr as `error: <message>`, with no
traceback, and no message ever quotes a link, a token or the key (ADR-0014).
"""

from __future__ import annotations

import argparse
import getpass
import re
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NoReturn

from pydantic import ValidationError

from frameflow.config import ConfigurationError, Settings, link_key, load_settings
from frameflow.infrastructure.logging import redact_secrets
from frameflow.security import LinkCipher, LinkDecryptError
from frameflow.security.link_crypto import KEY_VERSION, blob_version, cipher_from_key
from frameflow.storage import DatabaseUnavailableError, open_existing

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3

MAX_STDIN_CHARS = 4096
_LINK_PROMPT = "Shared album link: "
_ARGV_LINK_MESSAGE = "links are read from stdin, never from the command line"
# Anything that looks like a link, or a legacy album #<token> fragment (the token may hold an
# underscore), is refused before parsing.
_LINK_LIKE = re.compile(r"://|icloud\.com|#[A-Za-z0-9_]{8,}", re.IGNORECASE)
# argparse messages that name only options, never the values given.
_SAFE_PARSER_MESSAGES = ("the following arguments are required:",)


class CliError(Exception):
    """A failure with a fixed message, safe to print, and its exit code."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class _Parser(argparse.ArgumentParser):
    """argparse that never echoes argument values: stock messages can quote a link."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        if message.startswith(_SAFE_PARSER_MESSAGES):
            raise CliError(message, EXIT_USAGE)
        raise CliError("invalid arguments (see usage above)", EXIT_USAGE)


class Context:
    """Settings, key, database and input for one command, opened only when a command asks."""

    def __init__(self) -> None:
        self._settings: Settings | None = None
        self._connection: sqlite3.Connection | None = None
        self.secrets: list[str] = []

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            try:
                self._settings = load_settings()
            except ValidationError as exc:
                # pydantic messages include the input values; name only the settings.
                names = sorted({f"FRAMEFLOW_{str(e['loc'][0]).upper()}" for e in exc.errors()})
                raise CliError(f"invalid settings: {', '.join(names)}", EXIT_CONFIG) from None
        return self._settings

    def cipher(self) -> LinkCipher:
        """Return the link cipher. Called before any link is read, so a bad key costs nothing."""

        key = link_key(self.settings)
        if key is None:
            raise CliError("FRAMEFLOW_LINK_KEY is required to store a link", EXIT_CONFIG)
        self.secrets.append(key.get_secret_value())
        # New links use the key version the stored ones already carry (after a rotation).
        rows = self.connection().execute(
            "SELECT id, link_token_enc FROM libraries WHERE link_token_enc IS NOT NULL"
        )
        versions: list[int] = []
        for row in rows:
            try:
                versions.append(blob_version(str(row[0]), str(row[1])))
            except LinkDecryptError:
                continue  # an unreadable blob is reported when that link is read, not here
        return cipher_from_key(key, max(versions, default=KEY_VERSION))

    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            self._connection = open_existing(Path(self.settings.database_path))
        return self._connection

    def read_link(self) -> str:
        """Read one link: a hidden prompt on a terminal, otherwise one line of stdin."""

        if sys.stdin.isatty():
            text = getpass.getpass(_LINK_PROMPT)
        else:
            data = sys.stdin.read(MAX_STDIN_CHARS + 2)
            lines = [line for line in data.splitlines() if line.strip()]
            if len(data.rstrip("\r\n")) > MAX_STDIN_CHARS or len(lines) > 1:
                raise CliError("expected one link on stdin", EXIT_USAGE)
            text = lines[0] if lines else ""
        text = text.strip()
        if not text:
            raise CliError("no link given", EXIT_USAGE)
        self.secrets.append(text)
        return text

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None


Handler = Callable[[argparse.Namespace, Context], int]


def build_parser() -> argparse.ArgumentParser:
    # Imported here so `frameflow` (the server) never loads the CLI's commands.
    from frameflow.cli import admin, display, library

    parser = _Parser(prog="frameflow admin", description="FrameFlow operator commands.")
    groups = parser.add_subparsers(dest="group", required=True, metavar="{library,display,key}")
    library.register(groups)
    display.register(groups)
    admin.register(groups)
    return parser


def run(argv: Sequence[str]) -> int:
    """Run one admin command and return its exit code. argv excludes `admin` itself."""

    context = Context()
    try:
        if any(_LINK_LIKE.search(value) for value in argv):
            raise CliError(_ARGV_LINK_MESSAGE, EXIT_USAGE)
        args = build_parser().parse_args(list(argv))
        handler: Handler = args.handler
        return handler(args, context)
    except SystemExit as exc:  # --help
        return exc.code if isinstance(exc.code, int) else EXIT_OK
    except CliError as exc:
        return _fail(str(exc), exc.code)
    except (ConfigurationError, DatabaseUnavailableError) as exc:
        return _fail(str(exc), EXIT_CONFIG)
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            return _fail("database busy; try again", EXIT_FAILED)
        return _unexpected(exc, context)
    except KeyboardInterrupt:
        return _fail("interrupted", EXIT_FAILED)
    except Exception as exc:  # last-resort guard: no traceback, secrets redacted
        return _unexpected(exc, context)
    finally:
        context.close()


def _unexpected(exc: Exception, context: Context) -> int:
    detail = redact_secrets(str(exc), context.secrets)
    return _fail(f"unexpected {type(exc).__name__}: {detail}", EXIT_FAILED)


def _fail(message: str, code: int) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code
