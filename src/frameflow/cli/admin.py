"""`frameflow admin key rotate`: re-encrypt every stored link under a new FRAMEFLOW_LINK_KEY.

The old key is FRAMEFLOW_LINK_KEY. The new key comes from a hidden prompt, or from
FRAMEFLOW_LINK_KEY_NEW when there is no terminal, never from the command line. Output is
counts and key versions only (ADR-0014, RM7c).
"""

from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from frameflow.config import ConfigurationError, link_key
from frameflow.security import KeyRing, LinkCryptoError
from frameflow.security.link_crypto import MAX_KEY_VERSION, blob_version, decode_link_key
from frameflow.storage import LibraryRepository, LinkChangedError

from .main import EXIT_CONFIG, EXIT_OK, EXIT_USAGE, CliError, Context

NEW_KEY_ENV = "FRAMEFLOW_LINK_KEY_NEW"
_NEW_KEY_PROMPT = "New link key: "


def register(groups: Any) -> None:
    """Add the `key` command group to the admin parser."""

    group = groups.add_parser("key", help="manage the link encryption key")
    commands = group.add_subparsers(dest="command", required=True, metavar="{rotate}")
    rotate_parser = commands.add_parser(
        "rotate", help="re-encrypt every stored link under a new key (stop the server first)"
    )
    rotate_parser.add_argument(
        "--dry-run", action="store_true", help="check every link and write nothing"
    )
    rotate_parser.set_defaults(handler=rotate)


def rotate(args: argparse.Namespace, context: Context) -> int:
    old_secret = link_key(context.settings)
    if old_secret is None:
        raise CliError("FRAMEFLOW_LINK_KEY (the old key) is required", EXIT_CONFIG)
    context.secrets.append(old_secret.get_secret_value())
    old_key = decode_link_key(old_secret)
    new_key = _read_new_key(context)
    if new_key == old_key:
        raise CliError("the new key must differ from the old key", EXIT_USAGE)

    repository = LibraryRepository(context.connection())
    stored = {
        library.id: library.link_token_enc
        for library in repository.reference_libraries()
        if library.link_token_enc
    }
    if not stored:
        print("no stored links; nothing to rotate")
        return EXIT_OK
    try:
        versions = {blob_version(library_id, blob) for library_id, blob in stored.items()}
    except LinkCryptoError as exc:
        raise CliError(str(exc)) from None
    if len(versions) != 1:
        found = ", ".join(str(v) for v in sorted(versions))
        raise CliError(f"stored links use mixed key versions ({found}); refusing to rotate")
    old_version = versions.pop()
    if old_version >= MAX_KEY_VERSION:
        raise CliError("no newer key version is available")
    new_version = old_version + 1

    ring = KeyRing({old_version: old_key, new_version: new_key})
    changes: dict[str, tuple[str, str]] = {}
    try:
        for library_id, blob in stored.items():
            token = ring.decrypt(library_id, blob)
            context.secrets.append(token)
            changes[library_id] = (blob, ring.encrypt(library_id, token))
        for library_id, (_, replacement) in changes.items():  # the new blobs must read back
            ring.decrypt(library_id, replacement)
    except LinkCryptoError as exc:
        raise CliError(f"{exc}; nothing was written") from None

    count = len(changes)
    noun = "link" if count == 1 else "links"
    if args.dry_run:
        print(
            f"dry run: {count} {noun} would be rotated from key version {old_version} "
            f"to {new_version}; nothing written"
        )
        return EXIT_OK

    backup = _backup_path(context.connection(), old_version)
    if backup.exists():
        raise CliError(f"backup already exists, not overwriting: {backup}")
    _write_backup(context.connection(), backup)
    try:
        repository.replace_links(changes)
    except LinkChangedError as exc:
        raise CliError(str(exc)) from None
    print(f"backup: {backup}")
    print(f"rotated {count} {noun} from key version {old_version} to {new_version}")
    print("next: set FRAMEFLOW_LINK_KEY to the new key, then start FrameFlow")
    return EXIT_OK


def _read_new_key(context: Context) -> bytes:
    text = os.environ.get(NEW_KEY_ENV, "").strip()
    if not text:
        if not sys.stdin.isatty():
            raise CliError(
                f"no terminal to ask for the new key; set {NEW_KEY_ENV} instead", EXIT_USAGE
            )
        text = getpass.getpass(_NEW_KEY_PROMPT).strip()
    if not text:
        raise CliError("no new key given", EXIT_USAGE)
    context.secrets.append(text)
    try:
        return decode_link_key(SecretStr(text))
    except ConfigurationError:
        raise CliError("the new key must be 32 random bytes, base64-encoded", EXIT_USAGE) from None


def _backup_path(connection: sqlite3.Connection, old_version: int) -> Path:
    row = connection.execute("PRAGMA database_list").fetchone()
    database_file = str(row[2]) if row is not None else ""
    if not database_file:
        raise CliError("cannot back up an in-memory database")
    return Path(f"{database_file}.keyrot-v{old_version}.bak")


def _write_backup(connection: sqlite3.Connection, backup: Path) -> None:
    target = sqlite3.connect(backup)
    try:
        connection.backup(target)
    finally:
        target.close()
