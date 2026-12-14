import json
import urllib.request
from datetime import timedelta

import pytest

from backup_ledger.agent import scheduler as sch
from backup_ledger.agent.health import HealthServer, compute_verdict, healthcheck_cli
from tests.service.helpers import make_config, utc

NOW = utc(2026, 1, 10, 12, 0)
START = NOW - timedelta(days=5)


def ago(**kw):
    return NOW - timedelta(**kw)


def state(status="uploaded", ended=None, error=None, upload_at=None):
    return {
        "last_run": {
            "run_id": "r1",
            "status": status,
            "started_at": ended or ago(hours=2),
            "ended_at": ended or ago(hours=2),
            "error": error,
        },
        "last_upload": {"run_id": "r0", "at": upload_at or ago(hours=2), "bytes": 5}
        if upload_at != "none"
        else None,
    }


def verdict(st, overlaps=0, started=START, **cfg):
    config = make_config(**cfg)
    return compute_verdict(config, st, now=NOW, started_at=started, overlaps=overlaps)


def test_ok():
    v = verdict(state())
    assert v.ok and v.reason == "ok"


def test_ok_unchanged_with_old_upload_inside_window():
    # max_upload_age 24h + one 24h interval = 48h
    assert verdict(state("unchanged", upload_at=ago(hours=40))).ok


def test_iso_string_state():
    st = state()
    st["last_run"]["ended_at"] = ago(hours=1).isoformat().replace("+00:00", "Z")
    st["last_upload"]["at"] = ago(hours=1).isoformat()
    assert verdict(st).ok


def test_starting():
    v = verdict({"last_run": None, "last_upload": None}, started=ago(minutes=5))
    assert (v.ok, v.reason) == (False, "starting")


def test_no_run_for_long():
    v = verdict({"last_run": None, "last_upload": None}, started=ago(days=3))
    assert not v.ok and v.reason.startswith("no run for")


def test_failed():
    v = verdict(state("failed", error="postgres: connection refused"))
    assert (v.ok, v.reason) == (False, "last run failed: postgres: connection refused")


def test_stale_success():
    v = verdict(state(ended=ago(hours=31)), jitter=None, schedule="0 * * * *")
    # hourly: auto max_age = 2h
    assert (v.ok, v.reason) == (False, "last success 31h ago")


def test_explicit_max_age():
    assert not verdict(state(ended=ago(hours=5)), **{"health": {"max_age": "4h"}}).ok
    assert verdict(state(ended=ago(hours=3)), **{"health": {"max_age": "4h"}}).ok


def test_no_upload():
    v = verdict(state(upload_at=ago(hours=50)))
    assert (v.ok, v.reason) == (False, "no upload for 2d")
    v = verdict(state(upload_at=ago(hours=49)), schedule="0 */12 * * *")
    assert v.reason == "no upload for 2d"


def test_never_uploaded_counts_from_process_start():
    assert verdict(state(upload_at="none"), started=ago(hours=3)).ok
    v = verdict(state(upload_at="none"), started=ago(hours=60))
    assert v.reason == "no upload for 2d"


def test_overlaps():
    v = verdict(state(), overlaps=3)
    assert (v.ok, v.reason) == (False, "3 overlapping runs")
    assert verdict(state(), overlaps=2).ok


def test_running_state_judged_by_start_time():
    st = state("running", ended=ago(minutes=5))
    assert verdict(st).ok
    st = state("running", ended=ago(days=3))
    assert not verdict(st).ok


def test_no_schedule_still_reads_state():
    assert verdict(state(), schedule=None).ok
    assert not verdict(state("failed", error="x"), schedule=None).ok


@pytest.fixture
def server(tmp_path):
    st = {"value": state()}
    config = make_config()
    srv = HealthServer(
        config,
        tmp_path,
        version="9.9.9",
        load_state=lambda _d: st["value"],
        outbox_depth=lambda: 4,
        clock=lambda: NOW,
        started_at=START,
        port=0,
        host="127.0.0.1",
    )
    srv.start()
    srv.st = st
    yield srv
    srv.stop()


def get(srv, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}{path}", timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_healthz_and_status(server, tmp_path):
    sch.save_scheduler_state(
        tmp_path, sch.SchedulerState(consecutive_overlaps=1, next_run_at="2026-01-11T03:30:00Z")
    )
    assert get(server, "/healthz") == (200, "ok\n")
    code, body = get(server, "/status")
    doc = json.loads(body)
    assert code == 200
    assert set(doc) == {
        "healthy", "reason", "job", "version", "revision", "last_run", "last_upload",
        "next_run_at", "overlaps", "outbox_depth",
    }  # fmt: skip
    assert doc["healthy"] is True and doc["version"] == "9.9.9" and doc["outbox_depth"] == 4
    assert doc["next_run_at"] == "2026-01-11T03:30:00Z"
    assert doc["overlaps"]["consecutive"] == 1
    assert doc["last_run"]["status"] == "uploaded"
    assert "object_keys" not in doc["last_upload"]
    assert get(server, "/nope")[0] == 404


def test_503_body_is_reason(server):
    server.st["value"] = state("failed", error="boom")
    assert get(server, "/healthz") == (503, "last run failed: boom\n")
    assert get(server, "/status")[0] == 503


def test_healthcheck_cli(server, capsys):
    assert healthcheck_cli(server.port) == 0
    assert "ok" in capsys.readouterr().out
    server.st["value"] = state("failed", error="boom")
    assert healthcheck_cli(server.port) == 1
    assert "boom" in capsys.readouterr().out
    server.stop()
    assert healthcheck_cli(server.port if False else 1, timeout=1) == 1
