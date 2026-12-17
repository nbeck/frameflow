"""Library summaries shared by GET /status and the admin page (ADR-0015)."""

from datetime import UTC, datetime

from frameflow.api.schemas import LibrarySummary, ReferenceUsage
from frameflow.derivatives import DisplayImageCache
from frameflow.services.reference_fetch import ApplePause
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository
from frameflow.workers.reference_sync import ReferenceSyncState


def library_summaries(
    libraries: LibraryRepository,
    reference_sync: ReferenceSyncState,
    budget: RequestBudget,
    pause: ApplePause,
    cache: DisplayImageCache,
) -> list[LibrarySummary]:
    """Every library, with the reference worker's last poll and, for a reference library, its
    budget, the Apple pause and cache size. Ids, counts and times only: no link, token,
    provider state or provider asset ID (RM5c, RM7c)."""

    counts = libraries.available_photo_counts()
    reports = reference_sync.snapshot()
    paused_until = pause.ends_at()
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
                reference=(
                    None
                    if library.provider == "local"
                    else reference_usage(library.id, budget, paused_until, cache)
                ),
            )
        )
    return summaries


def reference_usage(
    library_id: str, budget: RequestBudget, paused_until: datetime | None, cache: DisplayImageCache
) -> ReferenceUsage:
    """A reference library's Apple budget, the Apple pause and its cache size."""

    usage = budget.usage(library_id)
    cache_bytes, cache_files = cache.library_usage(library_id)
    return ReferenceUsage(
        budget_library_used=usage.library_used,
        budget_library_limit=usage.library_limit,
        budget_global_used=usage.global_used,
        budget_global_limit=usage.global_limit,
        apple_paused_until=(
            paused_until.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if paused_until else None
        ),
        cache_bytes=cache_bytes,
        cache_files=cache_files,
    )
