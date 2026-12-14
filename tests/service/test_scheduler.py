import random
import threading
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from backup_ledger.agent import scheduler as sch
from tests.service.helpers import make_config, utc


class FakeLocked(Exception):
    pass


def test_next_tick_across_dst():
    tz = ZoneInfo("America/New_York")
    # 2026-03-08 is the spring-forward day: 03:30 local is EST (UTC-5) the day before and
    # EDT (UTC-4) on the day.
    before = sch.next_tick("30 3 * * *", utc(2026, 3, 7, 0, 0), tz)
    assert before == utc(2026, 3, 7, 8, 30)
    after = sch.next_tick("30 3 * * *", before, tz)
    assert after == utc(2026, 3, 8, 7, 30)
    assert after - before == timedelta(hours=23)


def test_next_tick_is_strictly_after():
    tz = ZoneInfo("UTC")
    tick = utc(2026, 1, 1, 3, 30)
    assert sch.next_tick("30 3 * * *", tick, tz) == utc(2026, 1, 2, 3, 30)


def test_default_jitter_hourly_and_daily():
    assert sch.default_jitter(3600) == 360
    assert sch.default_jitter(86400) == 600
    assert sch.effective_jitter(make_config(schedule="0 * * * *")) == 360
    assert sch.effective_jitter(make_config(schedule="30 3 * * *")) == 600
    assert sch.effective_jitter(make_config(schedule="30 3 * * *", jitter="2m")) == 120
    assert sch.effective_jitter(make_config(schedule=None)) == 0


def test_jitter_bounds():
    rng = random.Random(1)  # noqa: S311
    delays = [sch.jitter_delay(600, rng) for _ in range(500)]
    assert all(0 <= d <= 600 for d in delays)
    assert max(delays) > 300 and min(delays) < 300
    assert sch.jitter_delay(0, rng) == 0


def test_resolve_timezone(caplog):
    assert str(sch.resolve_timezone({"TZ": "Europe/Berlin"})) == "Europe/Berlin"
    assert str(sch.resolve_timezone({})) == "UTC"
    assert str(sch.resolve_timezone({"TZ": "Not/AZone"})) == "UTC"


def make_scheduler(tmp_path, run_fn, **kw):
    return sch.Scheduler(
        make_config(),
        {},
        tmp_path,
        run_fn,
        clock=lambda: utc(2026, 1, 1, 3, 30),
        locked_exceptions=(FakeLocked,),
        **kw,
    )


def test_overlap_counter_increments_and_resets(tmp_path):
    release = threading.Event()
    started = threading.Event()
    seen = []

    def run_fn(config, environ, *, state_dir, overlaps, on_start):
        seen.append(overlaps)
        on_start({"status": "running"})
        started.set()
        release.wait(5)

    reports = []
    s = make_scheduler(tmp_path, run_fn, on_start=reports.append)
    assert s.fire(utc(2026, 1, 1, 3, 30)) is True
    assert started.wait(5)
    assert s.fire(utc(2026, 1, 2, 3, 30)) is False
    assert s.fire(utc(2026, 1, 3, 3, 30)) is False
    state = sch.load_scheduler_state(tmp_path)
    assert state.consecutive_overlaps == 2
    assert state.last_overlap_at is not None
    assert len(state.overlap_ticks) == 2

    release.set()
    assert s.wait_idle(5)
    # a normal finish already reset it... but the run that started had overlaps=0
    assert seen == [0]
    started.clear()
    release.clear()
    # Skip two more ticks, then the next run gets overlaps=2 and resets on start.
    s2_run = threading.Event()

    def run2(config, environ, *, state_dir, overlaps, on_start):
        seen.append(overlaps)
        on_start({})
        s2_run.set()

    sch.save_scheduler_state(tmp_path, sch.SchedulerState(consecutive_overlaps=2))
    s.run_fn = run2
    assert s.fire(utc(2026, 1, 4, 3, 30)) is True
    s.wait_idle(5)
    assert seen == [0, 2]
    assert sch.load_scheduler_state(tmp_path).consecutive_overlaps == 0
    assert reports == [{"status": "running"}, {}]


def test_run_locked_counts_as_overlap(tmp_path):
    def run_fn(config, environ, *, state_dir, overlaps, on_start):
        raise FakeLocked

    s = make_scheduler(tmp_path, run_fn)
    assert s.fire(utc(2026, 1, 1, 3, 30)) is True
    s.wait_idle(5)
    assert sch.load_scheduler_state(tmp_path).consecutive_overlaps == 1


def test_crashing_run_does_not_kill_scheduler(tmp_path):
    def run_fn(config, environ, *, state_dir, overlaps, on_start):
        raise RuntimeError("boom")

    finished = []
    s = make_scheduler(tmp_path, run_fn, on_finish=lambda: finished.append(1))
    s.fire(utc(2026, 1, 1, 3, 30))
    s.wait_idle(5)
    assert finished == [1]
    assert s.fire(utc(2026, 1, 2, 3, 30)) is True
    s.wait_idle(5)


def test_run_forever_persists_next_run_and_fires(tmp_path):
    now = [utc(2026, 1, 1, 3, 29, 59)]
    fired = threading.Event()

    def run_fn(config, environ, *, state_dir, overlaps, on_start):
        fired.set()

    s = sch.Scheduler(
        make_config(jitter="0s"),
        {},
        tmp_path,
        run_fn,
        clock=lambda: now[0],
        locked_exceptions=(FakeLocked,),
    )
    # advance fake time on each wait so the loop never really sleeps
    real_wait = s._stop.wait

    def fake_wait(timeout=None):
        if timeout is None:
            return real_wait()
        now[0] += timedelta(seconds=timeout)
        return s._stop.is_set()

    s._stop.wait = fake_wait  # type: ignore[method-assign]
    t = threading.Thread(target=s.run_forever, daemon=True)
    t.start()
    assert fired.wait(5)
    s.stop()
    t.join(5)
    assert not t.is_alive()


def test_state_roundtrip_and_garbage(tmp_path):
    assert sch.load_scheduler_state(tmp_path) == sch.SchedulerState()
    (tmp_path / "scheduler.json").write_text("not json")
    assert sch.load_scheduler_state(tmp_path) == sch.SchedulerState()


@pytest.mark.parametrize("expr,expected", [("0 * * * *", (3600, 3600)), (None, (0, 0))])
def test_schedule_interval(expr, expected):
    assert sch.schedule_interval(expr) == expected
