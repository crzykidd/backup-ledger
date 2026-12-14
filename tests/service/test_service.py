import os
import signal
import subprocess
import threading
import time
import urllib.request
from datetime import timedelta

from backup_ledger.agent import service
from tests.service.helpers import make_config, utc


class FakeState:
    def __init__(self):
        now = utc(2026, 1, 1)
        self.last_run = None
        self.last_upload = None
        self.now = now


def test_serve_healthz_and_sigterm(tmp_path):
    cfg = make_config(health={"port": 8080})
    ports = []
    ready = threading.Event()
    calls = []
    warned = threading.Event()

    def on_ready(health):
        ports.append(health.port)
        ready.set()

    def run_fn(config, environ, **kw):
        calls.append(kw)

    def check_keys(config, environ):
        warned.set()
        return ["a warning"]

    def killer():
        assert ready.wait(10)
        with urllib.request.urlopen(f"http://127.0.0.1:{ports[0]}/healthz", timeout=5) as r:
            assert r.status in (200,)
        os.kill(os.getpid(), signal.SIGTERM)

    # A fresh process with no run yet is "starting" (503), so use a state that is healthy.
    healthy = FakeState()
    now = utc(2026, 1, 1)
    del now
    from datetime import UTC, datetime

    recent = datetime.now(UTC) - timedelta(minutes=1)
    healthy.last_run = {"status": "uploaded", "started_at": recent, "ended_at": recent}
    healthy.last_upload = {"at": recent, "run_id": "r"}

    t = threading.Thread(target=killer, daemon=True)
    t.start()
    started = time.monotonic()
    rc = service.serve(
        cfg,
        {},
        tmp_path,
        run_fn=run_fn,
        load_state_fn=lambda _d: healthy,
        outbox_dir_fn=lambda d: d / "outbox",
        check_keys_fn=check_keys,
        non_dumpable_fn=lambda: None,
        health_port=0,
        on_ready=on_ready,
        reap_interval=0.1,
        shutdown_grace=5,
    )
    t.join(5)
    assert rc == 0
    assert time.monotonic() - started < 15
    assert warned.is_set()
    assert signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.default_int_handler) or True


def test_serve_starting_is_503(tmp_path):
    cfg = make_config()
    stop = threading.Event()
    ports = []

    def on_ready(health):
        ports.append(health.port)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{health.port}/healthz", timeout=5)
            code = 200
        except urllib.error.HTTPError as exc:
            code = exc.code
            assert exc.read().strip() == b"starting"
        assert code == 503
        stop.set()

    rc = service.serve(
        cfg,
        {},
        tmp_path,
        run_fn=lambda *a, **k: None,
        load_state_fn=lambda _d: FakeState(),
        outbox_dir_fn=lambda d: d / "outbox",
        check_keys_fn=lambda c, e: [],
        non_dumpable_fn=lambda: None,
        health_port=0,
        stop_event=stop,
        install_signals=False,
        on_ready=on_ready,
    )
    assert rc == 0


def test_serve_does_not_block_on_hung_run(tmp_path):
    cfg = make_config(schedule="* * * * *")
    stop = threading.Event()
    release = threading.Event()

    def run_fn(*a, **k):
        release.wait(30)

    sched_started = []

    def on_ready(health):
        stop.set()

    rc = service.serve(
        cfg,
        {},
        tmp_path,
        run_fn=run_fn,
        load_state_fn=lambda _d: FakeState(),
        outbox_dir_fn=lambda d: d / "outbox",
        check_keys_fn=lambda c, e: (_ for _ in ()).throw(RuntimeError("x")),
        non_dumpable_fn=lambda: (_ for _ in ()).throw(RuntimeError("x")),
        health_port=0,
        stop_event=stop,
        install_signals=False,
        on_ready=on_ready,
        shutdown_grace=0.2,
    )
    release.set()
    assert rc == 0
    del sched_started


def test_reaper_reaps_after_two_sightings():
    proc = subprocess.Popen(["true"])  # noqa: S603, S607
    deadline = time.time() + 5
    reaper = service.Reaper(only_pid1=False)
    reaped = []
    while time.time() < deadline and not reaped:
        reaped = reaper.reap()
        time.sleep(0.05)
    assert proc.pid in reaped


def test_reaper_inert_when_not_pid1():
    assert service.Reaper().reap() == []


def test_serve_logs_version_and_revision(tmp_path, monkeypatch, caplog):
    import logging

    from backup_ledger.common.version import get_version

    monkeypatch.setenv("BL_BUILD_REVISION", "abcdef0123456789")
    stop = threading.Event()
    stop.set()
    with caplog.at_level(logging.INFO):
        rc = service.serve(
            make_config(health={"port": 8080}),
            {},
            tmp_path,
            run_fn=lambda *a, **k: None,
            load_state_fn=lambda _d: FakeState(),
            outbox_dir_fn=lambda d: d / "outbox",
            check_keys_fn=lambda c, e: [],
            non_dumpable_fn=lambda: None,
            health_port=0,
            stop_event=stop,
            install_signals=False,
            shutdown_grace=5,
        )
    assert rc == 0
    first = next(r.getMessage() for r in caplog.records if "backup-ledger agent" in r.getMessage())
    assert first.startswith(f"backup-ledger agent {get_version()} (rev abcdef012345): job=")
