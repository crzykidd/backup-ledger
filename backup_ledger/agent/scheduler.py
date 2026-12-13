"""The built-in cron scheduler (design §4.9).

The date maths (next tick, jitter) is in pure functions that take the clock as an
argument. :class:`Scheduler` wraps them with the overlap rule: a tick that fires while a
run is still going is not started, it is counted and persisted in ``scheduler.json``.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from croniter import croniter

from backup_ledger.common.config import MAX_JITTER_DEFAULT_S, AgentConfig
from backup_ledger.common.schedule import tick_gaps

log = logging.getLogger("backup_ledger.scheduler")

SCHEDULER_FILE = "scheduler.json"
MAX_RECORDED_OVERLAP_TICKS = 50
_WAIT_CHUNK_S = 30.0

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------- pure date maths


def resolve_timezone(environ: Mapping[str, str]) -> ZoneInfo:
    """``TZ`` from the environment, UTC when unset or unknown."""
    name = environ.get("TZ") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        log.warning("unknown TZ %r, using UTC", name)
        return ZoneInfo("UTC")


def next_tick(expression: str, after: datetime, tz: ZoneInfo) -> datetime:
    """The first cron tick strictly after ``after``, evaluated in ``tz``, returned in UTC."""
    local = after.astimezone(tz)
    nxt = croniter(expression, local).get_next(datetime)
    return nxt.astimezone(UTC)


def schedule_interval(expression: str | None) -> tuple[int, int]:
    """``(shortest, longest)`` gap in seconds between ticks; ``(0, 0)`` with no schedule."""
    if not expression:
        return 0, 0
    return tick_gaps(expression)


def default_jitter(interval_s: int) -> int:
    """``min(10m, 10% of the interval)``."""
    return min(MAX_JITTER_DEFAULT_S, interval_s // 10)


def effective_jitter(config: AgentConfig) -> int:
    if config.jitter is not None:
        return int(config.jitter)
    shortest, _ = schedule_interval(config.schedule)
    return default_jitter(shortest)


def jitter_delay(jitter_s: int, rng: random.Random | None = None) -> float:
    """A start delay, uniform in ``[0, jitter_s]``."""
    if jitter_s <= 0:
        return 0.0
    return (rng or random).uniform(0, jitter_s)


# ---------------------------------------------------------------- persisted scheduler state


@dataclass
class SchedulerState:
    consecutive_overlaps: int = 0
    last_overlap_at: str | None = None
    next_run_at: str | None = None
    # Tick times skipped since the last run started; a report's ``overlaps`` list (§5.3).
    overlap_ticks: list[str] = field(default_factory=list)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_scheduler_state(state_dir: Path) -> SchedulerState:
    try:
        raw = json.loads((Path(state_dir) / SCHEDULER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SchedulerState()
    if not isinstance(raw, dict):
        return SchedulerState()
    ticks = raw.get("overlap_ticks")
    return SchedulerState(
        consecutive_overlaps=int(raw.get("consecutive_overlaps") or 0),
        last_overlap_at=raw.get("last_overlap_at"),
        next_run_at=raw.get("next_run_at"),
        overlap_ticks=[str(t) for t in ticks] if isinstance(ticks, list) else [],
    )


def save_scheduler_state(state_dir: Path, state: SchedulerState) -> None:
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f"{SCHEDULER_FILE}.tmp"
    tmp.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    os.replace(tmp, directory / SCHEDULER_FILE)


def _default_locked_exceptions() -> tuple[type[BaseException], ...]:
    try:
        from backup_ledger.agent.run import RunLocked
    except ImportError:  # part 3a not importable (should not happen outside tests)
        return ()
    return (RunLocked,)


# --------------------------------------------------------------------------- scheduler


class Scheduler:
    """Fires ``run_fn`` on every cron tick, in a worker thread, one run at a time."""

    def __init__(
        self,
        config: AgentConfig,
        environ: Mapping[str, str],
        state_dir: Path,
        run_fn: Callable[..., Any],
        *,
        clock: Clock = utcnow,
        rng: random.Random | None = None,
        on_start: Callable[..., None] | None = None,
        on_finish: Callable[[], None] | None = None,
        locked_exceptions: tuple[type[BaseException], ...] | None = None,
        tz: ZoneInfo | None = None,
    ) -> None:
        self.config = config
        self.environ = environ
        self.state_dir = Path(state_dir)
        self.run_fn = run_fn
        self.clock = clock
        self.rng = rng or random.Random()  # noqa: S311 - jitter, not security
        self.on_start = on_start
        self.on_finish = on_finish
        self.locked_exceptions = (
            _default_locked_exceptions() if locked_exceptions is None else locked_exceptions
        )
        self.tz = tz or resolve_timezone(environ)
        self.jitter_s = effective_jitter(config)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    # -- state helpers

    def _record_overlap(self, tick: datetime) -> int:
        with self._lock:
            state = load_scheduler_state(self.state_dir)
            state.consecutive_overlaps += 1
            state.last_overlap_at = _iso(self.clock())
            state.overlap_ticks = (state.overlap_ticks + [_iso(tick)])[-MAX_RECORDED_OVERLAP_TICKS:]
            save_scheduler_state(self.state_dir, state)
            return state.consecutive_overlaps

    def _reset_overlaps(self) -> None:
        with self._lock:
            state = load_scheduler_state(self.state_dir)
            if state.consecutive_overlaps or state.overlap_ticks:
                state.consecutive_overlaps = 0
                state.overlap_ticks = []
                save_scheduler_state(self.state_dir, state)

    def _set_next_run(self, moment: datetime | None) -> None:
        with self._lock:
            state = load_scheduler_state(self.state_dir)
            state.next_run_at = _iso(moment) if moment else None
            save_scheduler_state(self.state_dir, state)

    # -- running

    @property
    def running(self) -> bool:
        worker = self._worker
        return worker is not None and worker.is_alive()

    def fire(self, tick: datetime) -> bool:
        """Handle one tick. Returns True if a run was started, False if it was an overlap."""
        with self._lock:
            if self.running:
                started = False
            else:
                overlaps = load_scheduler_state(self.state_dir).consecutive_overlaps
                self._worker = threading.Thread(
                    target=self._work, args=(overlaps,), name="backup-run", daemon=True
                )
                self._worker.start()
                started = True
        if not started:
            count = self._record_overlap(tick)
            log.warning(
                "tick %s skipped: previous run still going (%d in a row)", _iso(tick), count
            )
        return started

    def _work(self, overlaps: int) -> None:
        def started(*args: Any, **kwargs: Any) -> None:
            self._reset_overlaps()
            if self.on_start is not None:
                self.on_start(*args, **kwargs)

        try:
            self.run_fn(
                self.config,
                self.environ,
                state_dir=self.state_dir,
                overlaps=overlaps,
                on_start=started,
            )
        except self.locked_exceptions:
            count = self._record_overlap(self.clock())
            log.warning("another run holds the lock: counted as an overlap (%d in a row)", count)
        except Exception:
            log.exception("run crashed")
        else:
            self._reset_overlaps()
        finally:
            if self.on_finish is not None:
                try:
                    self.on_finish()
                except Exception:
                    log.exception("on_finish hook failed")

    def wait_idle(self, timeout: float | None = None) -> bool:
        worker = self._worker
        if worker is not None:
            worker.join(timeout)
        return not self.running

    def stop(self) -> None:
        self._stop.set()

    def _sleep_until(self, target: datetime) -> bool:
        """Wait until ``target``; False if stopped first."""
        while not self._stop.is_set():
            remaining = (target - self.clock()).total_seconds()
            if remaining <= 0:
                return True
            self._stop.wait(min(remaining, _WAIT_CHUNK_S))
        return False

    def run_forever(self) -> None:
        """Block, firing runs, until :meth:`stop`. A no-op without a schedule."""
        expression = self.config.schedule
        if not expression:
            log.info("no schedule configured: the built-in scheduler is idle")
            self._stop.wait()
            return
        while not self._stop.is_set():
            tick = next_tick(expression, self.clock(), self.tz)
            fire_at = tick + timedelta(seconds=jitter_delay(self.jitter_s, self.rng))
            self._set_next_run(fire_at)
            log.info("next run at %s (tick %s)", _iso(fire_at), _iso(tick))
            if not self._sleep_until(fire_at):
                break
            self.fire(tick)
        self._set_next_run(None)
