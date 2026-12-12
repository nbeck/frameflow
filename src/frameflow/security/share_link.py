"""Parsing of iCloud shared album links (ADR-0014). Pure string checks, no network.

Accepted shape: https://photos.icloud.com/shared/album/<TOKEN>, with an optional trailing
slash and an ignored fragment. Unverified: the shape comes from the spike-2 client's parsing
code, not from a second real link. Errors never quote the input.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from frameflow.providers.cloudkit import host_allowed

MAX_LINK_LENGTH = 2048
SHARE_HOST = "photos.icloud.com"
_PATH = re.compile(r"/shared/album/([A-Za-z0-9_-]{8,128})/?")
_LEGACY_HOSTS = frozenset({"www.icloud.com", "icloud.com", "share.icloud.com"})
_LEGACY_PATH = re.compile(r"/(sharedalbum|sharedstreams)(/|$)", re.IGNORECASE)
_UNSUPPORTED = "not a supported iCloud shared album link"
_LEGACY = (
    'this is an older iCloud "Public Website" album link; FrameFlow needs a link that starts '
    "https://photos.icloud.com/shared/album/. Older albums keep this kind of link until they are "
    "upgraded. Ask the album owner to open the album in Photos and choose Upgrade Album (Photos "
    "makes the upgraded album and removes the old one), then copy the upgraded album's link and "
    "send it"
)


class LinkFormatError(ValueError):
    """The text is not a supported shared album link. The message never quotes it."""


@dataclass(frozen=True)
class ShareLink:
    """A parsed shared album link. Only the bare token is kept."""

    provider: Literal["ck"]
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
    if host in _LEGACY_HOSTS and _LEGACY_PATH.search(parts.path):
        raise LinkFormatError(_LEGACY)
    if (
        parts.scheme != "https"
        or port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or "?" in link
        or host != SHARE_HOST
        or not host_allowed(link, (".icloud.com",))
    ):
        raise LinkFormatError(_UNSUPPORTED)
    match = _PATH.fullmatch(parts.path)
    if match is None:
        raise LinkFormatError(_UNSUPPORTED)
    return ShareLink(provider="ck", token=match.group(1))
