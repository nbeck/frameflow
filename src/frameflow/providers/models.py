"""Models used by file providers."""

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class FileCandidate:
    """Represents a candidate photo discovered by a provider."""

    library_id: str
    path: Path
    filename: str
    size: int
    modified_at: datetime


_STATE_KEYS = ("zone_name", "zone_owner", "partition_host", "sync_token")


@dataclass(frozen=True, slots=True)
class ReferenceState:
    """Provider state stored as libraries.provider_state JSON (ADR-0014). Holds no secret."""

    zone_name: str | None = None
    zone_owner: str | None = field(default=None, repr=False)
    partition_host: str | None = None
    sync_token: str | None = field(default=None, repr=False)

    def to_json(self) -> str:
        """Return the state as a JSON object string."""

        return json.dumps({key: getattr(self, key) for key in _STATE_KEYS}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str | None) -> "ReferenceState":
        """Parse stored state. None or an empty string is the empty state.

        Raises ValueError for text that is not a JSON object of optional strings.
        """

        if not text:
            return cls()
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("provider state must be a JSON object")
        values: dict[str, str | None] = {}
        for key in _STATE_KEYS:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"provider state field {key} must be a string")
            values[key] = value
        return cls(**values)


@dataclass(frozen=True, slots=True)
class RenditionRef:
    """The rendition FrameFlow would fetch for display. Never a URL."""

    name: str  # "resJPEGMed" | "resJPEGLarge" | "resOriginal"
    checksum: str  # the provider's opaque file checksum; RM5 re-renders when it changes
    size: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class ReferenceAsset:
    """One photo in a reference listing: a master plus, when present, its album entry.

    The entry fields (taken_at, added_at, orientation) are None when the listing had no
    entry for this master: keep the stored values.
    """

    provider_asset_id: str = field(repr=False)
    original_type: str  # UTI of the original, e.g. "public.heic"
    width: int  # original pixels
    height: int
    rendition: RenditionRef
    change_tag: str  # the master's change tag; RM5 re-renders when it changes
    taken_at: datetime | None
    added_at: datetime | None
    orientation: int | None


@dataclass(frozen=True, slots=True)
class ReferenceListing:
    """The result of ReferenceProvider.list_changes."""

    assets: tuple[ReferenceAsset, ...]  # new or changed; RM5 tells which by ID
    removed: frozenset[str]  # provider asset IDs removed; unknown IDs are no-ops
    complete: bool  # True for a full listing: anything stored and absent is removed
    state: ReferenceState  # store this after the listing is applied
    skipped_videos: int
    skipped_live_video_parts: int
    fingerprint_mismatches: int  # masters whose fingerprint differs from their ID
