"""Core domain models for FrameFlow."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# A library ID is a short operator-chosen slug, also used in cache paths (ADR-0014).
LIBRARY_ID_PATTERN = re.compile(r"[a-z0-9-]{1,32}")


def is_valid_library_id(library_id: str) -> bool:
    """Return True if library_id matches ^[a-z0-9-]{1,32}$ (ADR-0014).

    fullmatch, not match with $: Python's $ also matches before a trailing newline.
    """

    return LIBRARY_ID_PATTERN.fullmatch(library_id) is not None


@dataclass(frozen=True)
class Library:
    """One photo source that displays rotate through (ADR-0014).

    provider is "local", "ck" or "ss"; status is "ok", "degraded", "revoked" or "throttled".
    link_token_enc is the encrypted album link token (base64), None for a local library. It
    is left out of repr so it never reaches a log line. provider_state is JSON text.
    """

    id: str
    name: str
    provider: str
    status: str = "ok"
    status_detail: str | None = None
    link_token_enc: str | None = field(default=None, repr=False)
    provider_state: str | None = None
    throttled_until: datetime | None = None
    last_synced_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not is_valid_library_id(self.id):
            raise ValueError(f"Invalid library ID {self.id!r}: must match ^[a-z0-9-]{{1,32}}$")


@dataclass(frozen=True)
class Album:
    """A collection of photos within a library."""

    id: str
    library_id: str
    name: str


@dataclass(frozen=True)
class Photo:
    """A photo known to FrameFlow."""

    id: str
    library_id: str
    source_path: Path

    content_hash: str | None = None
    file_size: int = 0
    width: int = 0
    height: int = 0
    image_format: str = ""
    modified_at: datetime | None = None


@dataclass(frozen=True)
class Client:
    """A display client that consumes FrameFlow photos."""

    id: str
    name: str
    client_type: str


@dataclass(frozen=True)
class DisplayEvent:
    """A record of a photo being displayed by a client."""

    photo_id: str
    client_id: str
    displayed_at: datetime
