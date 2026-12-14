"""``serve``: the long-running agent (design §4.8, §4.9, §5.4).

The agent is PID 1 in its image, so this module also handles signals and zombie reaping.

Zombie reaping: there is no SIGCHLD handler, because ``subprocess`` needs to collect its
own children. Instead, while no run is active and only when running as PID 1, a periodic
pass peeks at waitable children (``waitid`` with ``WNOWAIT``) and reaps a PID only after
it was seen as a zombie on two passes in a row. A PID that old is an orphan reparented to
us, not a ``Popen`` that is about to be waited on.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType
from typing import Any

from backup_ledger.agent.health import HealthServer
from backup_ledger.agent.outbox import OutboxSender, send_now
from backup_ledger.agent.scheduler import Scheduler
from backup_ledger.common.config import AgentConfig
from backup_ledger.common.version import get_build_revision, get_version, version_string

log = logging.getLogger("backup_ledger.service")

SHUTDOWN_GRACE_S = 30.0
REAP_INTERVAL_S = 5.0


class Reaper:
    """Reaps orphaned zombies (see the module docstring)."""

    def __init__(self, *, only_pid1: bool = True) -> None:
        self.only_pid1 = only_pid1
        self._seen: set[int] = set()

    def reap(self) -> list[int]:
        if self.only_pid1 and os.getpid() != 1:
            return []
        reaped: list[int] = []
        current: set[int] = set()
        for _ in range(256):
            try:
                info = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                break
            if info is None:
                break
            pid = info.si_pid
            if pid in self._seen:
                try:
                    os.waitpid(pid, os.WNOHANG)
                    reaped.append(pid)
                except ChildProcessError:
                    pass
            else:
                current.add(pid)
                break  # waitid keeps returning the same zombie until it is reaped
        self._seen = current
        return reaped


def _default_load_state() -> Callable[[Path], Any]:
    from backup_ledger.common.state import load_state

    return load_state


def _default_run_once() -> Callable[..., Any]:
    from backup_ledger.agent.run import run_once

    return run_once


def _default_outbox_dir() -> Callable[[Path], Path]:
    from backup_ledger.common.report import outbox_dir

    return outbox_dir


def _default_check_keys() -> Callable[[AgentConfig, Mapping[str, str]], list[str]]:
    from backup_ledger.agent.keycheck import check_keys

    return check_keys


def _default_non_dumpable() -> Callable[[], None]:
    from backup_ledger.agent.sources._util import ensure_non_dumpable

    return ensure_non_dumpable


def serve(
    config: AgentConfig,
    environ: Mapping[str, str],
    state_dir: Path,
    *,
    run_fn: Callable[..., Any] | None = None,
    load_state_fn: Callable[[Path], Any] | None = None,
    outbox_dir_fn: Callable[[Path], Path] | None = None,
    check_keys_fn: Callable[[AgentConfig, Mapping[str, str]], list[str]] | None = None,
    non_dumpable_fn: Callable[[], None] | None = None,
    health_port: int | None = None,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    on_ready: Callable[[HealthServer], None] | None = None,
    shutdown_grace: float = SHUTDOWN_GRACE_S,
    reap_interval: float = REAP_INTERVAL_S,
) -> int:
    """Run until SIGTERM/SIGINT (or ``stop_event``). Returns the process exit code."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    stop = stop_event or threading.Event()

    try:
        (non_dumpable_fn or _default_non_dumpable())()
    except Exception as exc:
        log.warning("could not mark the process non-dumpable: %s", type(exc).__name__)

    version = get_version()
    log.info(
        "backup-ledger agent %s: job=%s schedule=%s",
        version_string(),
        config.job,
        config.schedule or "(none)",
    )

    previous: dict[int, Any] = {}
    if install_signals:

        def _on_signal(signum: int, _frame: FrameType | None) -> None:
            log.info("received %s, shutting down", signal.Signals(signum).name)
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, _on_signal)

    outbox_path = (outbox_dir_fn or _default_outbox_dir())(state_dir)
    sender = OutboxSender(outbox_path, config, environ)

    def _check() -> None:
        try:
            for warning in (check_keys_fn or _default_check_keys())(config, environ):
                log.warning("%s", warning)
        except Exception as exc:
            log.warning("key check could not run: %s", type(exc).__name__)

    threading.Thread(target=_check, name="keycheck", daemon=True).start()

    health = HealthServer(
        config,
        state_dir,
        version=version,
        revision=get_build_revision(),
        load_state=load_state_fn or _default_load_state(),
        outbox_depth=sender.depth,
        port=health_port,
    )

    def _send_running(report: Any = None, *_args: Any, **_kwargs: Any) -> None:
        if report is not None:
            send_now(config, environ, report)

    scheduler = Scheduler(
        config,
        environ,
        state_dir,
        run_fn or _default_run_once(),
        on_start=_send_running,
        on_finish=sender.wake,
    )
    reaper = Reaper()

    try:
        health.start()
        sender.start()
        sched_thread = threading.Thread(target=scheduler.run_forever, name="scheduler", daemon=True)
        sched_thread.start()
        if on_ready is not None:
            on_ready(health)
        while not stop.wait(reap_interval):
            if not scheduler.running:
                for pid in reaper.reap():
                    log.debug("reaped orphan %d", pid)
    finally:
        scheduler.stop()
        if not scheduler.wait_idle(shutdown_grace):
            log.warning("run still going after %.0fs, exiting anyway", shutdown_grace)
        sender.stop()
        health.stop()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    log.info("stopped")
    return 0
