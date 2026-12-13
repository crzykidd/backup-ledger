"""Missed-run and overlap detection (design §6.4).

Grace: ``max(5m, 25% of the schedule interval)`` plus the agent's jitter, capped at 1 h in
total; a per-job override replaces the whole computation. A job is ``missed`` when
``now > next_run_at + grace`` and no newer final report exists. Where the next run comes
from: ``schedule_override`` (cron, evaluated in the job's timezone, after the latest
final report, or after ``tracking_since`` when there is none) wins over the report's own
``next_run_at``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from ._fmt import fmt_clock

MIN_GRACE = timedelta(minutes=5)
MAX_GRACE = timedelta(hours=1)
MAX_JITTER = timedelta(minutes=10)
DEFAULT_OVERLAP_ALERT_AFTER = 3


@dataclass(frozen=True)
class ScheduleInput:
    now: datetime
    timezone: str = "UTC"
    report_schedule: str | None = None  # cron from the latest final report
    report_next_run_at: datetime | None = None  # from the latest final report
    last_report_at: datetime | None = None  # when the latest final report was received
    tracking_since: datetime | None = None  # when the job was first seen / configured
    schedule_override: str | None = None
    grace_override: timedelta | None = None
    jitter: timedelta | None = None  # None: agent default, min(10m, 10% of the interval)
    overlap_counts: tuple[int, ...] = ()  # overlaps listed per final report, newest first
    overlap_alert_after: int = DEFAULT_OVERLAP_ALERT_AFTER


@dataclass(frozen=True)
class ScheduleResult:
    expected_next_run_at: datetime | None
    grace: timedelta | None
    missed: bool
    awaiting_first_report: bool
    consecutive_overlaps: int
    overlap_alert: bool
    due_clock: str | None = None  # "HH:MM" in the job's timezone
    missed_since: datetime | None = None  # expected_next_run_at + grace


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def next_tick(expression: str, after: datetime, tz: ZoneInfo) -> datetime:
    local = after.astimezone(tz)
    return croniter(expression, local).get_next(datetime).astimezone(UTC)


def interval_after(expression: str, moment: datetime, tz: ZoneInfo) -> timedelta:
    """Gap between the cron tick at/after ``moment`` and the one following it."""
    local = moment.astimezone(tz)
    it = croniter(expression, local - timedelta(seconds=1))
    first = it.get_next(datetime)
    second = it.get_next(datetime)
    return second - first


def default_jitter(interval: timedelta) -> timedelta:
    return min(MAX_JITTER, interval / 10)


def compute_grace(
    interval: timedelta | None,
    jitter: timedelta | None = None,
    override: timedelta | None = None,
) -> timedelta:
    if override is not None:
        return override
    interval = interval or timedelta(0)
    if jitter is None:
        jitter = default_jitter(interval)
    return min(MAX_GRACE, max(MIN_GRACE, interval * 0.25) + jitter)


def consecutive_overlaps(counts_newest_first: tuple[int, ...] | list[int]) -> int:
    """Sum overlaps over consecutive reports, newest first, stopping at one with none."""
    total = 0
    for count in counts_newest_first:
        if count <= 0:
            break
        total += count
    return total


def expected_next_run(inp: ScheduleInput) -> datetime | None:
    tz = _tz(inp.timezone)
    if inp.schedule_override:
        base = inp.last_report_at or inp.tracking_since
        return next_tick(inp.schedule_override, base, tz) if base else None
    return inp.report_next_run_at


def evaluate_schedule(inp: ScheduleInput) -> ScheduleResult:
    tz = _tz(inp.timezone)
    has_report = inp.last_report_at is not None or inp.report_next_run_at is not None
    overlaps = consecutive_overlaps(inp.overlap_counts)
    alert = overlaps >= inp.overlap_alert_after > 0

    nxt = expected_next_run(inp)
    if nxt is None:
        return ScheduleResult(None, None, False, not has_report, overlaps, alert)

    cron = inp.schedule_override or inp.report_schedule
    interval: timedelta | None = None
    if cron:
        try:
            interval = interval_after(cron, nxt, tz)
        except Exception:
            interval = None
    grace = compute_grace(interval, inp.jitter, inp.grace_override)
    missed = inp.now > nxt + grace
    return ScheduleResult(
        expected_next_run_at=nxt,
        grace=grace,
        missed=missed,
        awaiting_first_report=not has_report and not missed,
        consecutive_overlaps=overlaps,
        overlap_alert=alert,
        due_clock=fmt_clock(nxt, tz),
        missed_since=nxt + grace,
    )
