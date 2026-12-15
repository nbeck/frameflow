"""Parsing of iCloud shared album links (ADR-0014). Pure string checks, no network.

Two shapes are accepted:

- "ck": https://photos.icloud.com/shared/album/<TOKEN>, with an optional trailing slash and
  an ignored fragment. Unverified: the shape comes from the spike-2 client's parsing code,
  not from a second real link.
- "ss" (legacy "Public Website" albums, ADR-0013): https://www.icloud.com/sharedalbum/#<TOKEN>
  or the same on icloud.com, with or without the trailing slash. The token is the whole
  fragment. Verified on one real link.

Errors never quote the input.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from frameflow.providers.cloudkit import host_allowed
from frameflow.providers.sharedstreams import computed_partition_host

MAX_LINK_LENGTH = 2048
SHARE_HOST = "photos.icloud.com"
_PATH = re.compile(r"/shared/album/([A-Za-z0-9_-]{8,128})/?")
_LEGACY_HOSTS = frozenset({"www.icloud.com", "icloud.com"})
_LEGACY_PATHS = frozenset({"/sharedalbum", "/sharedalbum/"})
_UNSUPPORTED = "not a supported iCloud shared album link"
_LEGACY_MALFORMED = (
    "This looks like an older iCloud shared album link, but the album code after # is missing "
    "or not valid. Copy the full link again."
)


class LinkFormatError(ValueError):
    """The text is not a supported shared album link. The message never quotes it."""


@dataclass(frozen=True)
class ShareLink:
    """A parsed shared album link. Only the bare token is kept."""

    provider: Literal["ck", "ss"]
    token: str = field(repr=False)

    def __str__(self) -> str:
        return f"ShareLink(provider={self.provider!r})"


def parse_share_link(text: str) -> ShareLink:
    """Return the token from a shared album link, or raise LinkFormatError."""

    link = text.strip()
    if not link or len(link) > MAX_LINK_LENGTH:
        raise LinkFormatError(_UNSUPPORTED)
    if any(ch.isspace() or not ch.isprintable() for ch in link):
        raise LinkFormatError(_UNSUPPORTED)
    try:
        parts = urlsplit(link)
        port = parts.port
    except ValueError:
        raise LinkFormatError(_UNSUPPORTED) from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or "?" in link
    ):
        raise LinkFormatError(_UNSUPPORTED)
    if host in _LEGACY_HOSTS and parts.path in _LEGACY_PATHS:
        # The token is the whole fragment. computed_partition_host holds the one token rule
        # (shape, and base62 partition characters), so a stored token always builds a provider.
        if computed_partition_host(parts.fragment) is None:
            raise LinkFormatError(_LEGACY_MALFORMED)
        return ShareLink(provider="ss", token=parts.fragment)
    if host != SHARE_HOST or not host_allowed(link, (".icloud.com",)):
        raise LinkFormatError(_UNSUPPORTED)
    match = _PATH.fullmatch(parts.path)
    if match is None:
        raise LinkFormatError(_UNSUPPORTED)
    return ShareLink(provider="ck", token=match.group(1))
