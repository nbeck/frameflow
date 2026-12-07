"""System endpoints."""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from frameflow.api.dependencies import (
    get_display_failures,
    get_library_repository,
    get_photo_service,
    get_reference_sync_state,
    get_scan_scheduler,
    get_settings,
    get_sync_state,
    require_admin_token,
)
from frameflow.api.schemas import (
    ConfigResponse,
    DisplayFailureSummary,
    LibrarySummary,
    SkippedFileSummary,
    StatusResponse,
    SyncResponse,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures
from frameflow.infrastructure.logging import get_logger
from frameflow.providers.local import SUPPORTED_IMAGE_EXTENSIONS
from frameflow.scanning import ScanScheduler, SyncAlreadyRunningError, SyncState
from frameflow.services import PhotoService
from frameflow.storage import DEFAULT_LIBRARY_ID, LibraryRepository
from frameflow.workers.reference_sync import ReferenceSyncState

_logger = get_logger("frameflow.api")

router = APIRouter(tags=["system"], dependencies=[Depends(require_admin_token)])


@router.get("/status", response_model=StatusResponse)
def status(
    photo_service: Annotated[PhotoService, Depends(get_photo_service)],
    settings: Annotated[Settings, Depends(get_settings)],
    sync_state: Annotated[SyncState, Depends(get_sync_state)],
    display_failures: Annotated[DisplayFailures, Depends(get_display_failures)],
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    reference_sync: Annotated[ReferenceSyncState, Depends(get_reference_sync_state)],
) -> StatusResponse:
    """Return API status and runtime health indicators."""

    library_path = settings.photo_library
    library_exists = Path(library_path).is_dir()
    photos = photo_service.list_photos(DEFAULT_LIBRARY_ID)
    photo_ids = {photo.id for photo in photos}

    return StatusResponse(
        status="ok",
        library_path=library_path,
        library_exists=library_exists,
        photo_count=len(photos),
        last_sync_completed_at=(
            sync_state.last_sync_completed_at.isoformat()
            if sync_state.last_sync_completed_at
            else None
        ),
        last_sync_photos_processed=sync_state.last_sync_photos_processed,
        last_sync_photos_skipped=sync_state.last_sync_photos_skipped,
        last_sync_skipped_files=[
            SkippedFileSummary(source_path=str(skipped.source_path), error=skipped.error)
            for skipped in sync_state.last_sync_skipped_files
        ],
        sync_running=sync_state.sync_running,
        # Only photos still in the library: a deleted or replaced file drops off.
        display_failures=[
            DisplayFailureSummary(
                photo_id=failure.photo_id,
                source_path=str(failure.source_path) if failure.source_path else None,
                error=failure.error,
            )
            for failure in display_failures.snapshot()
            if failure.photo_id in photo_ids
        ],
        libraries=_library_summaries(libraries, reference_sync),
    )


def _library_summaries(
    libraries: LibraryRepository, reference_sync: ReferenceSyncState
) -> list[LibrarySummary]:
    """Every library, with the reference worker's last poll. Ids and counts only: no link,
    token, provider state or provider asset ID (RM5c)."""

    counts = libraries.available_photo_counts()
    reports = reference_sync.snapshot()
    summaries = []
    for library in libraries.list():
        report = reports.get(library.id)
        summaries.append(
            LibrarySummary(
                id=library.id,
                provider=library.provider,
                status=library.status,
                status_detail=library.status_detail,
                last_synced_at=(
                    library.last_synced_at.isoformat() if library.last_synced_at else None
                ),
                photo_count=counts.get(library.id, 0),
                last_outcome=report.outcome if report else None,
                skipped_videos=report.skipped_videos if report else 0,
                skipped_live_video_parts=report.skipped_live_video_parts if report else 0,
            )
        )
    return summaries


@router.post("/sync", response_model=SyncResponse)
def trigger_sync(
    scheduler: Annotated[ScanScheduler, Depends(get_scan_scheduler)],
    sync_state: Annotated[SyncState, Depends(get_sync_state)],
) -> SyncResponse:
    """Trigger a single photo library synchronization run."""

    _logger.info("Manual sync requested")
    try:
        count = scheduler.run_once()
    except SyncAlreadyRunningError as exc:
        _logger.debug("Manual sync rejected: sync already in progress")
        raise HTTPException(status_code=409, detail="Sync already in progress.") from exc
    except Exception as exc:
        _logger.error("Manual sync failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Sync failed unexpectedly.") from exc
    _logger.info("Manual sync completed: %d photos processed", count)

    if sync_state.last_sync_completed_at is None:
        _logger.error("Sync completed but sync state was not updated")
        raise HTTPException(
            status_code=500,
            detail="Sync completed but state could not be read.",
        )
    return SyncResponse(
        status="ok",
        photos_processed=count,
        sync_completed_at=sync_state.last_sync_completed_at.isoformat(),
    )


@router.get("/config", response_model=ConfigResponse)
def config(
    settings: Annotated[Settings, Depends(get_settings)],
) -> ConfigResponse:
    """Return safe runtime configuration."""

    return ConfigResponse(
        library_path=settings.photo_library,
        environment=settings.environment,
        log_level=settings.log_level,
        supported_extensions=sorted(SUPPORTED_IMAGE_EXTENSIONS),
    )
