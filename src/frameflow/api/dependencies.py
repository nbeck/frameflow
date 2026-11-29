"""API dependency providers."""

import sqlite3
from functools import lru_cache
from pathlib import Path

from frameflow.config import Settings, load_settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.history import RotationHistoryRepository
from frameflow.rotation import RotationEngine
from frameflow.scanning import ScanScheduler, SyncState
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import PhotoRepository, initialize_database
from frameflow.workers.sync import get_shared_scheduler as _get_shared_scheduler
from frameflow.workers.sync import get_sync_state as _get_sync_state


@lru_cache
def get_settings() -> Settings:
    """Return the application settings."""

    return load_settings()


@lru_cache
def get_database_connection() -> sqlite3.Connection:
    """Return the shared SQLite database connection, initializing the schema on first run."""

    settings = load_settings()
    database_path = Path(settings.database_path)
    return initialize_database(database_path)


@lru_cache
def get_display_image_cache() -> DisplayImageCache:
    """Return the shared display JPEG cache."""

    settings = get_settings()
    return DisplayImageCache(
        root=Path(settings.generated_path),
        max_edge=settings.display_max_edge,
    )


@lru_cache
def get_display_failures() -> DisplayFailures:
    """Return the shared in-memory record of display JPEG failures."""

    return DisplayFailures()


def get_photo_service() -> PhotoService:
    """Return the photo service."""

    connection = get_database_connection()
    return PhotoService(
        photo_repository=PhotoRepository(connection),
        history_repository=RotationHistoryRepository(connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=get_display_image_cache(),
        display_failures=get_display_failures(),
    )


def get_sync_state() -> SyncState:
    """Return the shared in-memory sync state."""

    return _get_sync_state()


def get_scan_scheduler() -> ScanScheduler:
    """Return the shared ScanScheduler."""

    return _get_shared_scheduler(get_settings(), get_database_connection())
