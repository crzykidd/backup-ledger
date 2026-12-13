from datetime import UTC, datetime, timedelta

from backup_ledger.server.logic.schedule import (
    ScheduleInput,
    compute_grace,
    consecutive_overlaps,
    evaluate_schedule,
)

M = timedelta(minutes=1)
H = timedelta(hours=1)


def utc(*a):
    return datetime(*a, tzinfo=UTC)


def test_grace_formula_hourly_and_nightly_cap():
    assert compute_grace(H) == timedelta(minutes=21)  # 15m + 6m jitter
    assert compute_grace(24 * H) == H  # capped at 1 h
    assert compute_grace(2 * M) == timedelta(minutes=5) + timedelta(seconds=12)  # floor 5m
    assert compute_grace(H, jitter=timedelta(0)) == timedelta(minutes=15)
    assert compute_grace(24 * H, override=timedelta(hours=3)) == timedelta(hours=3)


def base(**kw):
    return ScheduleInput(
        now=kw.pop("now", utc(2026, 12, 14, 12)),
        **kw,
    )


def test_missed_after_next_run_plus_grace_in_non_utc_timezone():
    # 03:30 America/New_York (UTC-5 in December) = 08:30 UTC; nightly, grace 1 h.
    nxt = utc(2026, 12, 14, 8, 30)
    kw = dict(
        timezone="America/New_York",
        report_schedule="30 3 * * *",
        report_next_run_at=nxt,
        last_report_at=utc(2026, 12, 13, 8, 35),
    )
    inside = evaluate_schedule(base(now=nxt + timedelta(minutes=59), **kw))
    assert not inside.missed
    res = evaluate_schedule(base(now=nxt + timedelta(minutes=61), **kw))
    assert res.missed
    assert res.due_clock == "03:30"
    assert res.grace == H
    assert res.missed_since == nxt + H


def test_hourly_missed_uses_21_minutes():
    nxt = utc(2026, 12, 14, 11, 0)
    kw = dict(report_schedule="0 * * * *", report_next_run_at=nxt, last_report_at=nxt - H)
    assert not evaluate_schedule(base(now=nxt + timedelta(minutes=21), **kw)).missed
    assert evaluate_schedule(base(now=nxt + timedelta(minutes=22), **kw)).missed


def test_grace_override_wins():
    nxt = utc(2026, 12, 14, 8, 30)
    kw = dict(
        report_schedule="30 3 * * *",
        report_next_run_at=nxt,
        last_report_at=nxt - 24 * H,
        grace_override=timedelta(minutes=10),
    )
    assert evaluate_schedule(base(now=nxt + timedelta(minutes=11), **kw)).missed
    assert not evaluate_schedule(base(now=nxt + timedelta(minutes=9), **kw)).missed


def test_schedule_override_replaces_report():
    last = utc(2026, 12, 13, 4, 2)
    res = evaluate_schedule(
        base(
            now=utc(2026, 12, 14, 4, 30),
            report_schedule="0 0 * * 0",
            report_next_run_at=utc(2026, 12, 20, 0, 0),
            last_report_at=last,
            schedule_override="0 4 * * *",
        )
    )
    assert res.expected_next_run_at == utc(2026, 12, 14, 4, 0)
    assert not res.missed  # 04:30 is inside the 1 h grace
    later = evaluate_schedule(
        base(
            now=utc(2026, 12, 14, 5, 1),
            last_report_at=last,
            schedule_override="0 4 * * *",
        )
    )
    assert later.missed
    assert later.due_clock == "04:00"


def test_awaiting_first_report():
    res = evaluate_schedule(base(tracking_since=utc(2026, 12, 14, 11)))
    assert res.awaiting_first_report
    assert not res.missed
    assert res.expected_next_run_at is None


def test_override_without_report_is_awaiting_until_due_then_missed():
    kw = dict(schedule_override="0 4 * * *", tracking_since=utc(2026, 12, 14, 1))
    before = evaluate_schedule(base(now=utc(2026, 12, 14, 3), **kw))
    assert before.awaiting_first_report and not before.missed
    after = evaluate_schedule(base(now=utc(2026, 12, 14, 6), **kw))
    assert after.missed and not after.awaiting_first_report


def test_consecutive_overlaps_and_threshold():
    assert consecutive_overlaps((1, 1, 0, 5)) == 2
    assert consecutive_overlaps(()) == 0
    below = evaluate_schedule(base(overlap_counts=(1, 1)))
    assert below.consecutive_overlaps == 2 and not below.overlap_alert
    at = evaluate_schedule(base(overlap_counts=(2, 1, 0)))
    assert at.consecutive_overlaps == 3 and at.overlap_alert
    custom = evaluate_schedule(base(overlap_counts=(1, 1), overlap_alert_after=2))
    assert custom.overlap_alert
