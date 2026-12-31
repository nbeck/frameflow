# SPDX-License-Identifier: Apache-2.0
"""Page data for /admin. Builds plain rows for the templates; never passes a secret value."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import SecretStr

from frameflow.api.admin.timefmt import display_zone, format_duration, format_time
from frameflow.api.schemas import LibrarySummary
from frameflow.config import (
    ConfigurationError,
    Settings,
    link_key,
    parse_display_tokens,
    public_base_url,
    public_base_url_malformed,
)
from frameflow.config.loader import normalize_email
from frameflow.domain import Library
from frameflow.services.reference_synchronizer import ANOMALY
from frameflow.storage import DEFAULT_LIBRARY_ID
from frameflow.storage.displays import DisplayRow
from frameflow.workers.reference_sync import LibrarySyncReport

SET = "set"
NOT_SET = "not set"
FROM_ENV = "environment"
DEFAULT = "default"


@dataclass(frozen=True)
class SettingRow:
    label: str
    env: str
    value: str
    source: str


@dataclass(frozen=True)
class SettingGroup:
    title: str
    rows: tuple[SettingRow, ...]


def _secret_value(secret: SecretStr | None) -> str:
    """Only whether a secret is set, never its value. Blank counts as not set."""

    return SET if secret is not None and secret.get_secret_value().strip() else NOT_SET


def _display_tokens_value(settings: Settings) -> str:
    if _secret_value(settings.display_tokens) == NOT_SET:
        return NOT_SET
    try:
        return f"{SET} ({len(parse_display_tokens(settings))})"
    except ConfigurationError:
        return SET


def _admin_emails_value(settings: Settings) -> str:
    if settings.admin_emails is None or _secret_value(settings.admin_emails) == NOT_SET:
        return NOT_SET
    parts = settings.admin_emails.get_secret_value().split(",")
    count = len({normalize_email(part) for part in parts if part.strip()})
    return f"{SET} ({count})"


def settings_groups(settings: Settings) -> tuple[SettingGroup, ...]:
    """The Settings page: every setting, grouped. Secrets show only set / not set."""

    def row(label: str, field: str, value: object) -> SettingRow:
        source = FROM_ENV if field in settings.model_fields_set else DEFAULT
        return SettingRow(label, f"FRAMEFLOW_{field.upper()}", str(value), source)

    def on_off(value: bool) -> str:
        return "on" if value else "off"

    key = link_key(settings)
    return (
        SettingGroup(
            "Server",
            (
                row("Environment", "environment", settings.environment),
                row("Host", "host", settings.host),
                row("Port", "port", settings.port),
                row("Log level", "log_level", settings.log_level),
                row("Database", "database_path", settings.database_path),
                row("Generated images", "generated_path", settings.generated_path),
            ),
        ),
        SettingGroup(
            "Display",
            (
                row("Longest edge (px)", "display_max_edge", settings.display_max_edge),
                row("Repeat window (s)", "display_repeat_seconds", settings.display_repeat_seconds),
            ),
        ),
        SettingGroup(
            "Sync",
            (
                row("Photo library", "photo_library", settings.photo_library),
                row("Sync", "sync_enabled", on_off(settings.sync_enabled)),
                row("Sync interval (s)", "sync_interval_seconds", settings.sync_interval_seconds),
            ),
        ),
        SettingGroup(
            "Reference libraries",
            (
                row(
                    "Reference sync",
                    "reference_sync_enabled",
                    on_off(settings.reference_sync_enabled),
                ),
                row(
                    "Reference sync interval (s)",
                    "reference_sync_interval_seconds",
                    settings.reference_sync_interval_seconds,
                ),
                row(
                    "Max reference libraries",
                    "max_reference_libraries",
                    settings.max_reference_libraries,
                ),
                row(
                    "Cache per library (MB)",
                    "reference_cache_max_mb",
                    settings.reference_cache_max_mb,
                ),
                row(
                    "Apple requests per library per hour",
                    "apple_budget_per_library_per_hour",
                    settings.apple_budget_per_library_per_hour,
                ),
                row(
                    "Apple requests per hour",
                    "apple_budget_per_hour",
                    settings.apple_budget_per_hour,
                ),
            ),
        ),
        SettingGroup(
            "Security",
            (
                row("Admin token", "admin_token", _secret_value(settings.admin_token)),
                row("Display tokens", "display_tokens", _display_tokens_value(settings)),
                row("Link key", "link_key", SET if key is not None else NOT_SET),
                row("Auth disabled", "auth_disabled", "yes" if settings.auth_disabled else "no"),
            ),
        ),
        SettingGroup(
            "Admin page",
            (
                row(
                    "Access team domain",
                    "access_team_domain",
                    _secret_value(settings.access_team_domain),
                ),
                row("Access AUD tag", "access_aud", _secret_value(settings.access_aud)),
                row("Admin emails", "admin_emails", _admin_emails_value(settings)),
                row("Public base URL", "public_base_url", _public_base_url_value(settings)),
            ),
        ),
    )


def _public_base_url_value(settings: Settings) -> str:
    """Not a secret: the value, "not set", or "invalid (ignored)" (AD2b)."""

    base = public_base_url(settings)
    if base is not None:
        return base
    return "invalid (ignored)" if public_base_url_malformed(settings) else NOT_SET


# --- Overview, Libraries and Displays (AD1b) ---------------------------------------------
#
# Builders take repository rows and return plain view rows. Library.link_token_enc and
# DisplayRow.token_sha256 are read here at most as "is it set"; they never reach a view row.

NOT_SEEN_AFTER = timedelta(hours=24)
# "No photo served in 1 hour" (#197): how long without a photo, and how long before this
# time of day yesterday a photo still shows that the display is normally on now.
NOT_SERVED_AFTER = timedelta(hours=1)
SAME_TIME_WINDOW = timedelta(minutes=30)
CANNOT_SAVE = "Database can't save changes. Photos may stop being served; restart FrameFlow."
STATUS_UNAVAILABLE = "Status unavailable: database busy"
NEVER = "never"
DASH = "—"
SOURCE_TABLE = "displays table"
SOURCE_ENV = "frameflow.env"
PROVIDER_LABELS = {
    "local": "local folder",
    "ck": "iCloud shared album",
    "ss": "iCloud shared album (legacy)",
}


@dataclass(frozen=True)
class LibraryView:
    id: str
    name: str
    provider: str
    status: str
    status_detail: str | None
    photos: int
    last_sync: str
    displays: int


@dataclass(frozen=True)
class DisplayView:
    id: str
    library_id: str
    library_name: str
    source: str
    last_served: str
    created: str
    not_seen: bool
    url_stored: bool = False


@dataclass(frozen=True)
class AttentionItem:
    text: str
    href: str | None = None


@dataclass(frozen=True)
class DisplayCount:
    library_id: str
    library_name: str
    displays: int
    not_seen: int


@dataclass(frozen=True)
class Overview:
    attention: tuple[AttentionItem, ...]
    libraries: tuple[LibraryView, ...]
    display_counts: tuple[DisplayCount, ...]
    not_seen: tuple[DisplayView, ...]
    readable: bool = True


@dataclass(frozen=True)
class LibraryDetail:
    library: LibraryView
    link: str | None
    last_outcome: str
    skipped_videos: int
    skipped_live_video_parts: int
    cache: str | None
    displays: tuple[DisplayView, ...]


def when(moment: datetime | None, now: datetime) -> str:
    """A time and how long ago (or from now) it is: 2026-12-16 6:06 PM CST (3 h 2 min ago)."""

    if moment is None:
        return NEVER
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = (now - moment).total_seconds()
    relative = (
        f"{format_duration(seconds)} ago" if seconds >= 0 else f"in {format_duration(-seconds)}"
    )
    return f"{format_time(moment)} ({relative})"


def _parse_stored(value: str) -> datetime | None:
    """Parse a stored CURRENT_TIMESTAMP (UTC) value; None if it cannot be read."""

    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC) if value else None
    except ValueError:
        return None


def _ordered(libraries: list[Library]) -> list[Library]:
    """The default library first, then the others in repository order."""

    return sorted(libraries, key=lambda library: library.id != DEFAULT_LIBRARY_ID)


def library_views(
    libraries: list[Library],
    summaries: list[LibrarySummary],
    display_counts: dict[str, int],
    now: datetime,
) -> tuple[LibraryView, ...]:
    """One row per library, default first. display_counts includes environment displays."""

    by_id = {summary.id: summary for summary in summaries}
    views = []
    for library in _ordered(libraries):
        summary = by_id.get(library.id)
        views.append(
            LibraryView(
                id=library.id,
                name=library.name,
                provider=PROVIDER_LABELS.get(library.provider, library.provider),
                status=library.status,
                status_detail=library.status_detail,
                photos=summary.photo_count if summary else 0,
                last_sync=when(library.last_synced_at, now),
                displays=display_counts.get(library.id, 0),
            )
        )
    return tuple(views)


def display_views(
    table: list[DisplayRow],
    env_ids: list[str],
    libraries: list[Library],
    last_seen: dict[str, datetime],
    now: datetime,
) -> tuple[DisplayView, ...]:
    """Every display: environment displays (default library) first, then the table's.

    Startup refuses an id in both sources, so each id appears once. The digest stays unread.
    """

    names = {library.id: library.name for library in libraries}

    def view(
        display_id: str, library_id: str, source: str, created: str, url_stored: bool = False
    ) -> DisplayView:
        seen = last_seen.get(display_id)
        if seen is not None and seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        return DisplayView(
            id=display_id,
            library_id=library_id,
            library_name=names.get(library_id, library_id),
            source=source,
            last_served=when(seen, now),
            created=created,
            not_seen=seen is None or now - seen > NOT_SEEN_AFTER,
            url_stored=url_stored,
        )

    views = [view(display_id, DEFAULT_LIBRARY_ID, SOURCE_ENV, DASH) for display_id in env_ids]
    for row in table:
        created = _parse_stored(row.created_at)
        views.append(
            view(
                row.display_id,
                row.library_id,
                SOURCE_TABLE,
                format_time(created) if created else DASH,
                row.url_stored,
            )
        )
    return tuple(views)


def display_counts(displays: tuple[DisplayView, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for display in displays:
        counts[display.library_id] = counts.get(display.library_id, 0) + 1
    return counts


def same_time_yesterday(now: datetime) -> tuple[datetime, datetime]:
    """The window that ends at this time of day yesterday, on the operator's clock (TZ).

    It never looks past this time of day: a sleeping screen would then be flagged before its
    usual wake time. Screens sleep by the clock, so on the day the clocks change the window
    ends 23 or 25 hours ago.
    """

    yesterday = (now.astimezone(display_zone()) - timedelta(days=1)).astimezone(UTC)
    return yesterday - SAME_TIME_WINDOW, yesterday


def stopped_displays(
    display_ids: Iterable[str],
    last_seen: dict[str, datetime],
    served_yesterday: Collection[str],
    now: datetime,
) -> tuple[str, ...]:
    """The displays that normally show photos at this time of day but have stopped (#197).

    Served in the last 24 h, not in the last hour, and served just before this time yesterday.
    An idle display fails the first test and a screen asleep for the night fails the last.
    """

    def stopped(display_id: str) -> bool:
        seen = last_seen.get(display_id)
        if seen is None or display_id not in served_yesterday:
            return False
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=UTC)
        return NOT_SERVED_AFTER < now - seen <= NOT_SEEN_AFTER

    return tuple(display_id for display_id in display_ids if stopped(display_id))


def attention_items(
    libraries: tuple[LibraryView, ...],
    paused_until: datetime | None,
    displays: tuple[DisplayView, ...],
    failure_count: int,
    now: datetime,
    *,
    can_save: bool = True,
    readable: bool = True,
    stopped: tuple[str, ...] = (),
) -> tuple[AttentionItem, ...]:
    """The Overview's list, in a fixed order. Empty when nothing needs attention."""

    def library_href(view: LibraryView) -> str:
        return f"/admin/libraries/{view.id}"

    held = [view for view in libraries if view.status_detail == ANOMALY]
    items = [] if can_save else [AttentionItem(CANNOT_SAVE)]
    if not readable:
        items.append(AttentionItem(STATUS_UNAVAILABLE))
    items += [
        AttentionItem(
            f"Sync held for {view.name}: the removal guard stopped it.", library_href(view)
        )
        for view in held
    ]
    for view in libraries:
        if view.status == "revoked":
            detail = f" ({view.status_detail})" if view.status_detail else ""
            items.append(AttentionItem(f"{view.name}: link revoked{detail}", library_href(view)))
    for view in libraries:
        if view.status == "degraded" and view not in held:
            detail = f" ({view.status_detail})" if view.status_detail else ""
            items.append(AttentionItem(f"{view.name}: degraded{detail}", library_href(view)))
    if paused_until is not None and paused_until > now:
        items.append(AttentionItem(f"Apple requests paused until {when(paused_until, now)}"))
    for display in displays:
        if display.not_seen:
            seen = "never seen" if display.last_served == NEVER else "not seen in 24 h"
            items.append(
                AttentionItem(f"Display {display.id}: {seen}", f"/admin/displays/{display.id}")
            )
    items += [
        AttentionItem(
            f"Display {display_id}: no photo served in 1 hour", f"/admin/displays/{display_id}"
        )
        for display_id in stopped
    ]
    if failure_count > 0:
        noun = "photo" if failure_count == 1 else "photos"
        items.append(AttentionItem(f"{failure_count} {noun} can't be decoded."))
    return tuple(items)


def overview(
    libraries: tuple[LibraryView, ...],
    displays: tuple[DisplayView, ...],
    paused_until: datetime | None,
    failure_count: int,
    now: datetime,
    *,
    can_save: bool = True,
    readable: bool = True,
    stopped: tuple[str, ...] = (),
) -> Overview:
    """The Overview page. readable is False when the database could not be read: the libraries
    and displays are then empty, and the page leaves their tables out."""

    counts = tuple(
        DisplayCount(
            library_id=view.id,
            library_name=view.name,
            displays=view.displays,
            not_seen=sum(1 for d in displays if d.library_id == view.id and d.not_seen),
        )
        for view in libraries
    )
    return Overview(
        attention=attention_items(
            libraries,
            paused_until,
            displays,
            failure_count,
            now,
            can_save=can_save,
            readable=readable,
            stopped=stopped,
        ),
        libraries=libraries,
        display_counts=counts,
        not_seen=tuple(display for display in displays if display.not_seen),
        readable=readable,
    )


def library_detail(
    library: Library,
    view: LibraryView,
    report: LibrarySyncReport | None,
    cache_usage: tuple[int, int] | None,
    cache_limit_mb: int,
    displays: tuple[DisplayView, ...],
) -> LibraryDetail:
    """One library. The link shows only as set or missing; a local library has none."""

    link = None if library.provider == "local" else (SET if library.link_token_enc else "missing")
    cache = None
    if cache_usage is not None:
        used, files = cache_usage
        cache = f"{used / 1_000_000:.1f} MB of {cache_limit_mb} MB ({files} files)"
    return LibraryDetail(
        library=view,
        link=link,
        last_outcome=report.outcome if report else DASH,
        skipped_videos=report.skipped_videos if report else 0,
        skipped_live_video_parts=report.skipped_live_video_parts if report else 0,
        cache=cache,
        displays=tuple(display for display in displays if display.library_id == library.id),
    )
