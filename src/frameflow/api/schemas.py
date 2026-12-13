"""API response models for FrameFlow."""

from __future__ import annotations

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Response model for GET /health."""

    status: str


class PhotoSummary(BaseModel):
    """A single photo entry returned by GET /photos."""

    id: str
    source_path: str | None


class SkippedFileSummary(BaseModel):
    """A file the most recent sync could not read, as reported by GET /status."""

    source_path: str
    error: str


class DisplayFailureSummary(BaseModel):
    """A photo whose display JPEG could not be generated, as reported by GET /status."""

    photo_id: str
    source_path: str | None
    error: str


class ReferenceUsage(BaseModel):
    """A reference library's Apple request budget, the shared Apple pause and its cache (RM7c).

    Counts, an end time and byte totals only: never a link, token, URL or asset ID."""

    budget_library_used: int
    budget_library_limit: int
    budget_global_used: int
    budget_global_limit: int
    apple_paused_until: str | None  # UTC ISO 8601, or None when Apple is not paused
    cache_bytes: int
    cache_files: int


class LibrarySummary(BaseModel):
    """One library in GET /status (RM5c). Never holds a link, token, provider state or
    provider asset ID."""

    id: str
    provider: str
    status: str
    status_detail: str | None
    last_synced_at: str | None
    photo_count: int  # available photos
    # The reference worker's last poll since startup: None for a local library or before
    # the first poll. Skipped counts come from the last listing.
    last_outcome: str | None
    skipped_videos: int
    skipped_live_video_parts: int
    # None for a local library.
    reference: ReferenceUsage | None = None


class StatusResponse(BaseModel):
    """Response model for GET /status."""

    status: str
    library_path: str
    library_exists: bool
    photo_count: int
    last_sync_completed_at: str | None
    last_sync_photos_processed: int | None
    last_sync_photos_skipped: int | None
    last_sync_skipped_files: list[SkippedFileSummary]
    sync_running: bool
    display_failures: list[DisplayFailureSummary]
    libraries: list[LibrarySummary]


class SyncResponse(BaseModel):
    """Response model for POST /sync."""

    status: str
    photos_processed: int
    sync_completed_at: str


class ConfigResponse(BaseModel):
    """Response model for GET /config."""

    library_path: str
    environment: str
    log_level: str
    supported_extensions: list[str]
