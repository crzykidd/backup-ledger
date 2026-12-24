from datetime import UTC, datetime, timedelta

from backup_ledger.server.logic.health import job_health, overall_health
from backup_ledger.server.logic.schedule import ScheduleResult
from backup_ledger.server.logic.status import RunInfo, job_status
from backup_ledger.server.logic.verify import (
    KIND_ANOMALY,
    KIND_INCONSISTENT,
    KIND_TAMPER,
    Finding,
    VerifyResult,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
OK_RUN = RunInfo("uploaded", NOW - timedelta(hours=1))


def sched(**kw):
    d = dict(
        expected_next_run_at=None,
        grace=None,
        missed=False,
        awaiting_first_report=False,
        consecutive_overlaps=0,
        overlap_alert=False,
        due_clock="03:30",
        missed_since=NOW - timedelta(hours=2),
    )
    d.update(kw)
    return ScheduleResult(**d)


def st(**kw):
    kw.setdefault("latest_run", OK_RUN)
    kw.setdefault("verify", VerifyResult())
    kw.setdefault("schedule", sched())
    return job_status(now=NOW, **kw)


def test_ok_and_awaiting_and_disabled():
    assert st().state == "ok" and st().reason == "ok" and st().healthy
    waiting = st(latest_run=None, verify=None)
    assert (waiting.state, waiting.reason) == ("awaiting", "awaiting first report")
    assert waiting.healthy
    off = st(enabled=False, schedule=sched(missed=True))
    assert off.state == "disabled" and off.healthy


def test_reason_strings_exact():
    assert st(schedule=sched(missed=True)).reason == "missed run (due 03:30)"
    failed = RunInfo("failed", NOW, "pg_dump:  exit 1\nconnection refused")
    assert st(latest_run=failed).reason == "last run failed: pg_dump: exit 1 connection refused"
    assert (
        st(verify=VerifyResult(not_verified=("newest object 3d old",))).reason
        == "not verified: newest object 3d old"
    )
    assert (
        st(verify=VerifyResult(findings=(Finding(KIND_TAMPER, "hide marker"),))).reason
        == "tamper: hide marker"
    )
    assert st(verify=VerifyResult(stale="no upload for 50h")).reason == "stale: no upload for 50h"
    assert (
        st(schedule=sched(overlap_alert=True, consecutive_overlaps=3)).reason
        == "3 overlaps in a row"
    )
    assert (
        st(verify=VerifyResult(listing_errors=("daily: AccessDenied",))).reason
        == "verification failing: daily: AccessDenied"
    )
    assert st(revision_problem="agent 5, server accepts 1-2").reason == (
        "agent revision out of range: agent 5, server accepts 1-2"
    )


def test_inconsistent_reason_and_more_suffix():
    v = VerifyResult(
        findings=(
            Finding(KIND_INCONSISTENT, "unchanged since a hidden object"),
            Finding(KIND_TAMPER, "hide marker"),
        )
    )
    assert st(verify=v).reason == "inconsistent: unchanged since a hidden object (+1 more)"


def test_precedence_chain():
    everything = dict(
        verify=VerifyResult(
            findings=(Finding(KIND_TAMPER, "hide marker"),),
            not_verified=("x",),
            stale="no upload for 50h",
            listing_errors=("e",),
        ),
        schedule=sched(missed=True, overlap_alert=True, consecutive_overlaps=3),
        latest_run=RunInfo("failed", NOW, "boom"),
        revision_problem="r",
    )
    s = st(**everything)
    assert [c.kind for c in s.conditions] == [
        "tamper",
        "not_verified",
        "verification_failing",
        "stale",
        "missed",
        "failed",
        "revision",
        "overlap",
    ]
    assert s.state == "tamper"
    # tamper beats missed
    assert (
        st(
            verify=VerifyResult(findings=(Finding(KIND_TAMPER, "hide marker"),)),
            schedule=sched(missed=True),
        ).state
        == "tamper"
    )
    # not verified > stale > missed > failed > overlap
    assert st(verify=VerifyResult(not_verified=("x",), stale="y")).state == "not_verified"
    assert st(verify=VerifyResult(stale="y"), schedule=sched(missed=True)).state == "stale"
    failed = RunInfo("failed", NOW, "boom")
    assert st(schedule=sched(missed=True), latest_run=failed).state == "missed"
    assert st(latest_run=failed, schedule=sched(overlap_alert=True)).state == "failed"
    assert st(verify=VerifyResult(stale="y"), latest_run=failed).state == "stale"


def test_since_values():
    s = st(schedule=sched(missed=True))
    assert s.since == NOW - timedelta(hours=2)
    f = st(latest_run=RunInfo("failed", NOW - timedelta(hours=5), "x"))
    assert f.since == NOW - timedelta(hours=5)


def test_job_health():
    assert job_health(st()) == (200, "ok")
    assert job_health(st(latest_run=None, verify=None)) == (200, "awaiting first report")
    assert job_health(st(schedule=sched(missed=True))) == (503, "missed run (due 03:30)")


def test_overall_health():
    good = st()
    bad = st(schedule=sched(missed=True))
    assert overall_health({"a": good, "b": st(enabled=False)}) == (200, "ok")
    assert overall_health({}) == (200, "ok")
    code, body = overall_health(
        {"zeta": bad, "a": good, "beta": st(verify=VerifyResult(stale="no upload for 50h"))}
    )
    assert code == 503
    assert body.splitlines() == ["beta: stale: no upload for 50h", "zeta: missed run (due 03:30)"]
    assert overall_health({"x": st(enabled=False, schedule=sched(missed=True))})[0] == 200


SIZE_WARNING = Finding(
    KIND_ANOMALY, "newest object 10.0x the recent maximum size", "daily", "j/daily/x", NOW
)


def test_size_warning_alone_keeps_the_job_ok_and_healthy():
    s = st(verify=VerifyResult(warnings=(SIZE_WARNING,)))
    assert (s.state, s.reason) == ("ok", "ok") and s.healthy
    assert s.warning is not None
    assert s.warning.reason == "anomaly: newest object 10.0x the recent maximum size"
    assert [c.kind for c in s.conditions] == ["warning"]
    assert job_health(s) == (200, "ok")
    assert overall_health({"j": s}) == (200, "ok")


def test_tamper_outranks_a_size_warning():
    tamper = Finding(KIND_TAMPER, "hide marker", "daily", "j/daily/y", NOW)
    s = st(verify=VerifyResult(findings=(tamper,), warnings=(SIZE_WARNING,)))
    assert (s.state, s.reason) == ("tamper", "tamper: hide marker")
    assert [c.kind for c in s.conditions] == ["tamper", "warning"]
    assert job_health(s) == (503, "tamper: hide marker")
