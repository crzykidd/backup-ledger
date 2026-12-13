"""Small formatting helpers shared by the logic modules."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo


def fmt_age(delta: timedelta) -> str:
    """``42m``, ``50h``, ``3d``: minutes under 1 h, hours under 72 h, otherwise days."""
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 72 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def fmt_clock(moment: datetime, tz: tzinfo | None = None) -> str:
    """``HH:MM`` in ``tz`` (the job's timezone) or in the moment's own zone."""
    if tz is not None:
        moment = moment.astimezone(tz)
    return moment.strftime("%H:%M")
