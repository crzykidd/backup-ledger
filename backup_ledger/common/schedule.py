"""Cron helpers: validation and the gaps between ticks (design §4.9)."""

from datetime import UTC, datetime

from croniter import croniter

# Gaps are measured in UTC from a fixed anchor so results are deterministic. DST shifts
# change a gap by at most an hour and don't matter for the rules that use these numbers.
_ANCHOR = datetime(2026, 1, 1, tzinfo=UTC)
_SAMPLE_TICKS = 64


def validate_cron(expression: str) -> None:
    """Raise ValueError unless ``expression`` is a standard 5-field cron expression."""
    if len(expression.split()) != 5:
        raise ValueError("expected a 5-field cron expression such as '30 3 * * *'")
    if not croniter.is_valid(expression):
        raise ValueError(f"'{expression}' is not a valid cron expression")


def tick_gaps(expression: str) -> tuple[int, int]:
    """Return ``(shortest, longest)`` gap in seconds between consecutive ticks.

    Samples a run of consecutive ticks; enough to cover monthly and yearly schedules.
    """
    it = croniter(expression, _ANCHOR)
    previous = it.get_next(datetime)
    gaps: list[int] = []
    for _ in range(_SAMPLE_TICKS):
        current = it.get_next(datetime)
        gaps.append(int((current - previous).total_seconds()))
        previous = current
    return min(gaps), max(gaps)
