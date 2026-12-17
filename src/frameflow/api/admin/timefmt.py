# SPDX-License-Identifier: Apache-2.0
"""Times on the admin page: shown in a named zone, always with its abbreviation.

The zone is the TZ environment variable when it names an IANA zone, else UTC. The container
sets no TZ by default, so the operator sets TZ (for example America/Chicago) in frameflow.env.
"""

import os
from datetime import UTC, datetime, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from frameflow.infrastructure.logging import get_logger

_logger = get_logger("frameflow.api.admin")


@lru_cache
def display_zone() -> tzinfo:
    """Return the zone named by TZ (a leading ':' is allowed), or UTC."""

    name = os.environ.get("TZ", "").strip().removeprefix(":")
    if not name:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _logger.warning("admin page: TZ is not an IANA zone name; showing times in UTC")
        return UTC


def format_time(moment: datetime) -> str:
    """Format as 2026-12-16 6:06 PM CST in the display zone (naive values are taken as UTC)."""

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local = moment.astimezone(display_zone())
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{local:%Y-%m-%d} {hour}:{local:%M} {suffix} {local.tzname()}"


def format_duration(seconds: float) -> str:
    """Format a length of time coarsely: 45 s, 12 min, 5 h 3 min, 2 d 4 h."""

    total = max(0, int(seconds))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min"
    return f"{secs} s"
