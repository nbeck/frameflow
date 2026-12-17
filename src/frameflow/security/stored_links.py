"""Fail-closed startup check of stored album links (ADR-0014)."""

from __future__ import annotations

import sqlite3

from frameflow.config import ConfigurationError, Settings, link_key

from .link_crypto import (
    KEY_VERSION,
    LinkCryptoError,
    blob_version,
    cipher_from_key,
    display_blob_version,
)


def stored_key_version(connection: sqlite3.Connection) -> int:
    """Return the key version the stored blobs carry: links and display URLs (ADR-0015).

    A new blob is written at this version, so after a rotation it matches the rest and the
    next rotation does not refuse with mixed versions. With nothing stored it is KEY_VERSION.
    An unreadable blob is skipped here; it is reported when it is read.
    """

    versions: list[int] = []
    links = connection.execute(
        "SELECT id, link_token_enc FROM libraries WHERE link_token_enc IS NOT NULL"
    )
    for row in links:
        try:
            versions.append(blob_version(str(row[0]), str(row[1])))
        except LinkCryptoError:
            continue
    displays = connection.execute(
        "SELECT display_id, token_ciphertext FROM displays WHERE token_ciphertext IS NOT NULL"
    )
    for row in displays:
        try:
            versions.append(display_blob_version(str(row[0]), str(row[1])))
        except LinkCryptoError:
            continue
    return max(versions, default=KEY_VERSION)


def verify_stored_links(settings: Settings, connection: sqlite3.Connection) -> int:
    """Raise ConfigurationError unless every reference library's link can be decrypted.

    - Any reference library (provider other than local) requires FRAMEFLOW_LINK_KEY.
    - A reference library with no stored link is refused.
    - Each stored link is decrypted once and the result discarded, so a wrong but valid key
      (for example a restore with the wrong env file) stops startup, naming the library.

    Returns the number of reference libraries checked. Messages hold no key or link.
    """

    rows = connection.execute(
        "SELECT id, link_token_enc FROM libraries WHERE provider != 'local' ORDER BY id"
    ).fetchall()
    references = [(str(row[0]), None if row[1] is None else str(row[1])) for row in rows]
    if not references:
        return 0

    key = link_key(settings)
    if key is None:
        raise ConfigurationError(
            f"FRAMEFLOW_LINK_KEY is required: {len(references)} reference "
            f"{'library exists' if len(references) == 1 else 'libraries exist'}"
        )
    cipher = cipher_from_key(key)
    for library_id, blob in references:
        if blob is None:
            raise ConfigurationError(
                f"library '{library_id}' has no stored link "
                f"(run: frameflow admin library set-link {library_id})"
            )
        try:
            cipher.decrypt(library_id, blob)
        except LinkCryptoError as exc:
            raise ConfigurationError(str(exc)) from None
    return len(references)
