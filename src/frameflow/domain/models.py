"""Core domain models for FrameFlow."""

from __future__ import annotations

import hashlib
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
class LocalSource:
    """A photo whose original is a file FrameFlow can read (ADR-0012)."""

    path: Path


@dataclass(frozen=True)
class ReferenceSource:
    """A photo that lives at a provider and has no local original (ADR-0013).

    provider_asset_id is left out of repr: logs never include raw provider asset IDs
    (ADR-0014). rendition_checksum is the stored checksum of the display rendition, passed
    to the provider on a fetch. It is not part of the photo's identity, so it is left out of
    comparison, hashing and repr.
    """

    provider: str
    provider_asset_id: str = field(repr=False)
    rendition_checksum: str | None = field(default=None, repr=False, compare=False)


PhotoSource = LocalSource | ReferenceSource


def reference_photo_id(provider: str, library_id: str, provider_asset_id: str) -> str:
    """Return the Photo.id of a reference photo (ADR-0013, rule 2).

    The ID is "<provider>-<sha256 hex of "<provider>\n<library_id>\n<provider_asset_id>">":
    fixed length, only [a-z0-9-], scoped to the library, and free of the raw asset ID, which
    can contain "/" and "+".
    """

    digest = hashlib.sha256(f"{provider}\n{library_id}\n{provider_asset_id}".encode()).hexdigest()
    return f"{provider}-{digest}"


def split_photo_id(photo_id: str) -> tuple[str | None, str]:
    """Split a Photo.id into (provider prefix, body).

    A reference ID is "<provider>-<sha256 hex>" (ADR-0013), so "ck-3f9a..." gives
    ("ck", "3f9a..."). A local ID is a bare SHA-256 hex digest with no "-", so it gives
    (None, the whole ID).
    """

    provider, separator, body = photo_id.partition("-")
    if not separator:
        return None, photo_id
    return provider, body


@dataclass(frozen=True)
class Photo:
    """A photo known to FrameFlow.

    source says where the photo lives: a local file or a provider reference (ADR-0013).
    """

    id: str
    library_id: str
    source: PhotoSource

    content_hash: str | None = None
    file_size: int = 0
    width: int = 0
    height: int = 0
    image_format: str = ""
    modified_at: datetime | None = None

    @property
    def source_path(self) -> Path | None:
        """The original file's path for a local photo; None for a reference photo."""

        return self.source.path if isinstance(self.source, LocalSource) else None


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
