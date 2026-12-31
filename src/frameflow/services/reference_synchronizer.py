"""Apply one reference provider listing to one reference library (ADR-0013, RM5b).

Nothing in the server calls this yet: the RM5c worker will. The worker owns scheduling, the
global throttle pause, per-poll link decryption and failure isolation between libraries.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum

from frameflow.derivatives import DisplayImageCache
from frameflow.domain import Library, Photo, ReferenceSource
from frameflow.infrastructure.logging import get_logger, redact_secrets
from frameflow.providers import (
    LinkRevoked,
    ReferenceAsset,
    ReferenceListing,
    ReferenceProvider,
    ReferenceState,
    Throttled,
)
from frameflow.storage import (
    LibraryRepository,
    PhotoRepository,
    ReferenceApplyOutcome,
    ReferencePhotoValues,
    rollback_if_open,
)

_logger = get_logger("frameflow.services.reference_sync")

# A provider error can quote a signed asset or album URL; none reaches the log.
_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)

MIN_THROTTLE_SECONDS = 60
ANOMALY = "anomaly"
ANOMALY_ACCEPTED = "anomaly-accepted"
LINK_REVOKED = "link_revoked"

# Uniform type identifiers of originals, as image_format values. Anything else falls back to
# the UTI's last segment in upper case. Display always uses the JPEG rendition, so this value
# is informational only.
_FORMATS = {
    "public.jpeg": "JPEG",
    "public.heic": "HEIC",
    "public.heif": "HEIF",
    "public.png": "PNG",
    "public.tiff": "TIFF",
    "com.compuserve.gif": "GIF",
    "org.webmproject.webp": "WEBP",
}


class ReferenceSyncOutcome(Enum):
    """What one sync did. Only APPLIED wrote photos and advanced the provider state."""

    APPLIED = "applied"
    HELD_ANOMALY = "held_anomaly"  # library set degraded/anomaly
    THROTTLED = "throttled"  # library set throttled; the worker pauses every library
    LINK_REVOKED = "link_revoked"  # library set degraded/link_revoked
    LIBRARY_GONE = "library_gone"  # removed mid-poll: nothing written
    LINK_CHANGED = "link_changed"  # set-link ran mid-poll: nothing written
    FAILED = "failed"  # provider or database error: nothing written, status unchanged


@dataclass(frozen=True)
class ReferenceSyncResult:
    """The outcome of one sync, with counts only: never IDs, links or tokens."""

    outcome: ReferenceSyncOutcome
    complete: bool = False
    stored_available: int = 0  # N: available rows before the sync
    removals: int = 0  # R: available rows the listing would remove
    inserted: int = 0
    updated: int = 0
    reappeared: int = 0
    removed_kept: int = 0
    removed_deleted: int = 0
    cache_files_deleted: int = 0
    skipped_videos: int = 0
    skipped_live_video_parts: int = 0
    fingerprint_mismatches: int = 0
    throttled_until: datetime | None = None


class ReferenceSynchronizer:
    """Poll a reference provider and apply the listing to one library.

    The connection must be this synchronizer's own, never the server's shared request
    connection: apply_reference_changes runs BEGIN IMMEDIATE ... COMMIT on it, and another
    thread using the same connection could commit or roll back that transaction early. The
    RM5c worker opens a dedicated connection for it.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        cache: DisplayImageCache,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._connection = connection
        self._photos = PhotoRepository(connection)
        self._libraries = LibraryRepository(connection)
        self._cache = cache
        self._clock = clock or (lambda: datetime.now(UTC))

    def sync(
        self,
        library: Library,
        provider: ReferenceProvider,
        *,
        full_relist: bool = False,
        secrets: Iterable[str] = (),
    ) -> ReferenceSyncResult:
        """List changes from provider and apply them to library.

        library is the row as read when the poll started: its link_token_enc must still be
        stored when the listing is written, and its status_detail says whether an anomaly
        was accepted. full_relist drops the sync token, so the provider returns a complete
        listing (the daily re-list). secrets (the decrypted link token) are redacted from
        any logged error.

        Never raises for provider or database errors: they come back as an outcome.
        """

        slug = library.id
        try:
            state = ReferenceState.from_json(library.provider_state)
            if full_relist:
                state = replace(state, sync_token=None)
            listing = provider.list_changes(state)
        except Throttled as exc:
            return self._throttled(library, exc.retry_after)
        except LinkRevoked:
            skipped = self._write_status(library, "degraded", LINK_REVOKED)
            if skipped is not None:
                return ReferenceSyncResult(skipped)
            _logger.warning("Reference sync %s: link revoked; library degraded", slug)
            return ReferenceSyncResult(ReferenceSyncOutcome.LINK_REVOKED)
        except Exception as exc:  # the poll fails; nothing is written
            return self._failed(slug, "listing", exc, secrets)

        try:
            return self._apply(library, listing)
        except Exception as exc:  # e.g. database locked: rolled back, retried next poll
            return self._failed(slug, "apply", exc, secrets)

    def _apply(self, library: Library, listing: ReferenceListing) -> ReferenceSyncResult:
        slug = library.id
        present = _present_values(listing.assets)
        present_ids = set(present)
        stored = self._photos.reference_rows(slug)
        available = {row.provider_asset_id for row in stored if row.available}

        removed = set(listing.removed)
        if listing.complete:
            # On a full listing, anything stored and absent is removed (ADR-0013, rule 5).
            removed |= {row.provider_asset_id for row in stored}
        removed -= present_ids
        n = len(available)
        r = len(removed & available)
        counts = ReferenceSyncResult(
            ReferenceSyncOutcome.APPLIED,
            complete=listing.complete,
            stored_available=n,
            removals=r,
            skipped_videos=listing.skipped_videos,
            skipped_live_video_parts=listing.skipped_live_video_parts,
            fingerprint_mismatches=listing.fingerprint_mismatches,
        )

        if n > 0 and r * 2 > n and library.status_detail != ANOMALY_ACCEPTED:
            # Held: nothing applied, provider state not advanced. Recomputed every poll.
            skipped = self._write_status(library, "degraded", ANOMALY)
            if skipped is not None:
                return replace(counts, outcome=skipped)
            _logger.warning(
                "Reference sync %s held: listing would remove %d of %d available photos"
                " (complete=%s); run `frameflow admin library accept-sync %s` to apply it",
                slug,
                r,
                n,
                listing.complete,
                slug,
            )
            return replace(counts, outcome=ReferenceSyncOutcome.HELD_ANOMALY)

        result = self._photos.apply_reference_changes(
            slug,
            library.link_token_enc,
            list(present.values()),
            removed,
            listing.state.to_json(),
            self._clock(),
        )
        if result.outcome is ReferenceApplyOutcome.LIBRARY_GONE:
            _logger.info("Reference sync %s: library removed during the poll", slug)
            return replace(counts, outcome=ReferenceSyncOutcome.LIBRARY_GONE)
        if result.outcome is ReferenceApplyOutcome.LINK_CHANGED:
            _logger.info("Reference sync %s: link changed during the poll; discarded", slug)
            return replace(counts, outcome=ReferenceSyncOutcome.LINK_CHANGED)

        # Only after the commit: a rolled-back transaction must leave every file in place.
        deleted = self._delete_cache_files(slug, library.provider, result.stale_photo_ids)
        _logger.info(
            "Reference sync %s: %d new, %d updated, %d back, %d removed (%d kept for history),"
            " %d cache files deleted, complete=%s, skipped %d videos and %d live video parts",
            slug,
            result.inserted,
            result.updated,
            result.reappeared,
            result.removed_kept + result.removed_deleted,
            result.removed_kept,
            deleted,
            listing.complete,
            listing.skipped_videos,
            listing.skipped_live_video_parts,
        )
        return replace(
            counts,
            inserted=result.inserted,
            updated=result.updated,
            reappeared=result.reappeared,
            removed_kept=result.removed_kept,
            removed_deleted=result.removed_deleted,
            cache_files_deleted=deleted,
        )

    def _throttled(self, library: Library, retry_after: float) -> ReferenceSyncResult:
        until = self._clock() + timedelta(seconds=max(retry_after, MIN_THROTTLE_SECONDS))
        # Keep an operator's accept-sync: it is consumed only by a successful apply.
        detail = ANOMALY_ACCEPTED if library.status_detail == ANOMALY_ACCEPTED else None
        # The pause is the provider's, not the link's: it still applies if the status is skipped.
        self._write_status(library, "throttled", detail, until)
        _logger.warning(
            "Reference sync %s: throttled by the provider until %s", library.id, until.isoformat()
        )
        return ReferenceSyncResult(ReferenceSyncOutcome.THROTTLED, throttled_until=until)

    def _write_status(
        self,
        library: Library,
        status: str,
        detail: str | None,
        throttled_until: datetime | None = None,
    ) -> ReferenceSyncOutcome | None:
        """Write a status under the link this poll started with (RM5b Q1).

        Returns None when written. If the library was removed, or `library set-link` replaced
        its link during the poll, nothing is written and the matching outcome comes back, so a
        poll that began under the old link cannot change the new link's status.
        """

        if self._libraries.set_status(
            library.id,
            status,
            detail,
            throttled_until,
            expected_link_token_enc=library.link_token_enc,
        ):
            return None
        if self._libraries.get(library.id) is None:
            _logger.info("Reference sync %s: library removed during the poll", library.id)
            return ReferenceSyncOutcome.LIBRARY_GONE
        _logger.info("Reference sync %s: link changed during the poll; status kept", library.id)
        return ReferenceSyncOutcome.LINK_CHANGED

    def _failed(
        self, slug: str, phase: str, exc: Exception, secrets: Iterable[str]
    ) -> ReferenceSyncResult:
        rollback_if_open(self._connection)
        _logger.warning(
            "Reference sync %s failed during %s: %s: %s",
            slug,
            phase,
            type(exc).__name__,
            _URL_PATTERN.sub("<url>", redact_secrets(str(exc), secrets)),
        )
        return ReferenceSyncResult(ReferenceSyncOutcome.FAILED)

    def _delete_cache_files(self, library_id: str, provider: str, photo_ids: Iterable[str]) -> int:
        """Delete the display JPEGs of stale photos. Returns how many files were deleted.

        Each path must sit exactly at <recipe dir>/<library_id>/<shard>/<id>.jpg with no
        symlinked directory on the way, so nothing outside the cache is touched. A failure
        is logged and skipped: the row no longer points at the file, and RM7's purge
        covers leftovers.
        """

        deleted = 0
        for photo_id in photo_ids:
            # The asset ID is not needed for the path; it is never logged.
            photo = Photo(id=photo_id, library_id=library_id, source=ReferenceSource(provider, ""))
            path = self._cache.path_for(photo)
            recipe_dir = path.parents[2]
            try:
                expected = recipe_dir.resolve() / library_id / path.parent.name
                if path.parent.resolve() != expected:
                    _logger.warning(
                        "Reference sync %s: skipped a cache file outside the cache", library_id
                    )
                    continue
                if path.is_file() or path.is_symlink():
                    path.unlink()
                    deleted += 1
            except OSError as exc:
                _logger.warning(
                    "Reference sync %s: could not delete a cache file: %s",
                    library_id,
                    type(exc).__name__,
                )
        return deleted


def _present_values(assets: Iterable[ReferenceAsset]) -> dict[str, ReferencePhotoValues]:
    """Map each listed asset to its row values, keyed by asset ID; a repeated ID keeps the last."""

    values: dict[str, ReferencePhotoValues] = {}
    for asset in assets:
        values[asset.provider_asset_id] = ReferencePhotoValues(
            provider_asset_id=asset.provider_asset_id,
            file_size=asset.rendition.size,
            width=asset.width,
            height=asset.height,
            image_format=image_format(asset.original_type),
            # taken_at, then added_at; None keeps the stored date, or first seen on insert.
            modified_at=asset.taken_at or asset.added_at,
            rendition_checksum=asset.rendition.checksum,
            change_tag=asset.change_tag,
        )
    return values


def image_format(uti: str) -> str:
    """Return the image_format value for an original's UTI, e.g. public.heic gives HEIC."""

    known = _FORMATS.get(uti.lower())
    if known is not None:
        return known
    return uti.rsplit(".", 1)[-1].upper()[:16] or "UNKNOWN"
