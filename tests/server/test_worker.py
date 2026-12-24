"""The background worker against moto buckets and a local alert stub."""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

pytest.importorskip("moto")
from moto import mock_aws  # noqa: E402

from backup_ledger.server import hooks  # noqa: E402
from backup_ledger.server.logic.listing import ListingError  # noqa: E402
from backup_ledger.server.models import (  # noqa: E402
    AlertEvent,
    AlertStateRow,
    AuditLog,
    BucketCheck,
    Job,
    JobFinding,
    KnownMarker,
    Run,
    Verification,
)
from backup_ledger.server.worker import prune_history  # noqa: E402
from tests.server.conftest import BASE, do_setup, post_form  # noqa: E402
from tests.server.stack import SECRETS, Capture, Stack, start_stub  # noqa: E402


@pytest.fixture
def stack(tmp_path):
    srv, url = start_stub()
    with mock_aws():
        yield Stack(tmp_path, url)
    srv.shutdown()


def _status(stack, slug="forgejo"):
    with stack.db() as s:
        job = s.scalar(select(Job).where(Job.slug == slug))
        return job.status, job.status_detail


def _health(stack, slug="forgejo"):
    resp = stack.client.get(f"/health/jobs/{slug}")
    return resp.status_code, resp.get_data(as_text=True).strip()


def test_report_then_verify_is_ok(stack):
    key = stack.key()
    stack.put(key, 100)
    assert stack.post(stack.uploaded(key, 100, run_id="r1")).status_code == 201
    # Between the report and the first verification the job is not healthy.
    assert _health(stack) == (503, "pending first verification")
    stack.worker.verify(stack.job_id())
    assert _status(stack) == ("ok", "ok")
    assert _health(stack) == (200, "ok")
    with stack.db() as s:
        run = s.scalar(select(Run).where(Run.run_id == "r1"))
        assert run.verify_status == "verified" and run.verified_at is not None
        ver = s.scalars(select(Verification)).all()
        assert [v.status for v in ver] == ["verified"] and ver[0].newest_key == key
        assert ver[0].newest_bytes == 100 and ver[0].matched_run_pk == run.id
        assert s.scalar(select(BucketCheck)).status == "ok"
        job = s.scalar(select(Job))
        assert job.tiers[0].expected_interval_s == 25 * 3600
    assert stack.webhooks() == []


def test_unchanged_is_verified_against_the_reference(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    stack.post(stack.unchanged("r1", key, 100))
    stack.worker.verify(stack.job_id())
    assert _health(stack) == (200, "ok")
    with stack.db() as s:
        run = s.scalar(select(Run).where(Run.status == "unchanged"))
        assert run.verify_status == "verified"
        assert run.unchanged_since_run_pk is not None


def test_hidden_object_is_tamper_alerted_once_and_acknowledged(stack):
    old, new = stack.key(), stack.key()
    stack.put(old, 100)
    stack.put(new, 110)
    stack.post(stack.uploaded(old, 100, run_id="r1"))
    stack.post(stack.uploaded(new, 110, run_id="r2"))
    job_id = stack.job_id()
    stack.worker.verify(job_id)
    assert _health(stack) == (200, "ok")

    stack.hide(old)  # a write-only key can add a delete marker
    stack.worker.verify(job_id)
    status, detail = _status(stack)
    assert status == "tamper" and detail.startswith("tamper: hide marker")
    code, body = _health(stack)
    assert code == 503 and body.startswith("tamper: hide marker")
    sent = stack.webhooks()
    assert [(e["event"], e["kind"], e["state"]) for e in sent] == [("alert", "tamper", "failing")]
    # Verifying again must not alert again (no reminder before realert_interval).
    stack.worker.verify(job_id)
    assert len(stack.webhooks()) == 1
    with stack.db() as s:
        assert [f.reason for f in s.scalars(select(JobFinding))] == ["tamper: hide marker"]
        marker = s.scalar(select(KnownMarker))
        assert marker.object_key == old and marker.acknowledged_at is None
        assert s.scalar(select(AlertStateRow)).failing is True

    # An admin acknowledges it in the UI (POST + CSRF); it is audit-logged.
    do_setup(stack.client, stack.settings)
    resp = post_form(stack.client, "/jobs/forgejo/acknowledge", {}, page="/jobs/forgejo")
    assert resp.status_code == 302
    with stack.db() as s:
        assert s.scalar(select(KnownMarker)).acknowledged_by == "admin"
        entry = s.scalar(select(AuditLog).where(AuditLog.action == "finding.acknowledged"))
        assert entry.target == "forgejo" and old in entry.detail
    stack.worker.verify(job_id)
    assert _status(stack) == ("ok", "ok")
    assert _health(stack) == (200, "ok")
    assert [(e["event"], e["kind"]) for e in stack.webhooks()] == [
        ("alert", "tamper"),
        ("recovery", "tamper"),
    ]


def test_lifecycle_hide_is_expected_not_tamper(stack):
    """Issue #14: a marker the bucket's lifecycle rule placed on schedule is no finding."""
    from dataclasses import replace

    from tests.server.stack import moto_lister

    old, new = stack.key(), stack.key()
    stack.put(old, 100)
    stack.put(new, 110)
    stack.post(stack.uploaded(old, 100, run_id="r1"))
    stack.post(stack.uploaded(new, 110, run_id="r2"))
    stack.hide(old)

    def aged_lister(*args):
        # moto stamps everything "now"; pretend `old` was uploaded 30 d 6 h before its marker
        versions, markers = moto_lister(*args)
        shift = timedelta(days=30, hours=6)
        return [
            replace(v, last_modified=v.last_modified - shift) if v.key == old else v
            for v in versions
        ], markers

    stack.worker.lister = aged_lister
    job_id = stack.job_id()
    stack.worker.verify(job_id)
    assert _status(stack)[0] == "tamper"  # lifecycle_hide_after unset: today's behaviour

    stack.settings.config.buckets[0].lifecycle_hide_after = 30 * 86400
    stack.worker.verify(job_id)
    assert _status(stack) == ("ok", "ok")
    assert _health(stack) == (200, "ok")
    with stack.db() as s:
        assert s.scalars(select(JobFinding)).all() == []
        latest = s.scalars(select(Verification).order_by(Verification.id.desc())).first()
        assert (latest.hide_markers, latest.lifecycle_hides) == (0, 1)

    # The job page shows the count; acknowledging leaves lifecycle markers alone.
    do_setup(stack.client, stack.settings)
    page = stack.client.get("/jobs/forgejo", base_url=BASE).get_data(as_text=True)
    assert "Lifecycle hides" in page
    post_form(stack.client, "/jobs/forgejo/acknowledge", {}, page="/jobs/forgejo")
    with stack.db() as s:
        assert s.scalar(select(KnownMarker)).acknowledged_at is None


def test_hiding_the_latest_object_is_tamper_even_when_acknowledged(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    job_id = stack.job_id()
    stack.worker.verify(job_id)
    stack.hide(key)
    stack.worker.verify(job_id)
    assert _status(stack)[0] == "tamper"
    with stack.db() as s:
        for m in s.scalars(select(KnownMarker)):
            m.acknowledged_at = datetime.now(UTC)
        s.commit()
    stack.worker.verify(job_id)
    status, detail = _status(stack)
    assert status == "tamper" and "object hidden" in detail
    with stack.db() as s:
        assert s.scalar(select(Run)).verify_status == "tamper"


def test_unreported_object_is_tamper(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    time.sleep(1.1)  # S3 timestamps have one-second resolution
    stack.put(stack.key(), 100)  # nobody reported this one
    stack.worker.verify(stack.job_id())
    assert _status(stack)[0] == "ok"  # the report may still be in flight
    stack.now_offset = timedelta(minutes=30)
    stack.worker.verify(stack.job_id())
    assert _status(stack) == ("tamper", "tamper: unreported object")


def _ramp_then_spike(stack):
    for i in range(5):
        key = stack.key()
        stack.put(key, 100)
        stack.post(stack.uploaded(key, 100, run_id=f"r{i}"))
    big = stack.key()
    stack.put(big, 1000)
    stack.post(stack.uploaded(big, 1000, run_id="rbig"))
    return big


def test_size_anomaly_is_a_warning_not_tamper(stack):
    """Issue #15: a size spike alerts once at low priority, but health stays 200."""
    big = _ramp_then_spike(stack)
    job_id = stack.job_id()
    stack.worker.verify(job_id)
    assert _status(stack) == ("ok", "ok")
    assert _health(stack) == (200, "ok")
    assert [(e["event"], e["kind"]) for e in stack.webhooks()] == [("alert", "warning")]
    assert stack.webhooks()[0]["reason"] == "anomaly: newest object 10.0x the recent maximum size"
    with stack.db() as s:
        rows = s.scalars(select(JobFinding)).all()
        assert [(f.kind, f.object_key) for f in rows] == [("anomaly", big)]
        assert s.scalar(select(Run).where(Run.run_id == "rbig")).verify_status == "verified"
    stack.worker.verify(job_id)  # no second alert, no reminder
    assert len(stack.webhooks()) == 1

    do_setup(stack.client, stack.settings)
    home = stack.client.get("/", base_url=BASE).get_data(as_text=True)
    assert "size warning" in home
    page = stack.client.get("/jobs/forgejo", base_url=BASE).get_data(as_text=True)
    assert "Warnings" in page and "10.0x the recent maximum size" in page


def test_size_anomaly_check_off_for_a_job(stack):
    from backup_ledger.server.config import JobOverride

    stack.settings.config.jobs["forgejo"] = JobOverride(size_anomaly_factor="off")
    _ramp_then_spike(stack)
    stack.worker.verify(stack.job_id())
    assert _status(stack) == ("ok", "ok")
    assert stack.webhooks() == []
    with stack.db() as s:
        assert s.scalars(select(JobFinding)).all() == []


def test_missed_run_alerts_and_recovers(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    job_id = stack.job_id()
    stack.worker.verify(job_id)
    assert _status(stack)[0] == "ok"

    stack.now_offset = timedelta(hours=3)  # the hourly run never arrived
    stack.worker.tick()  # no listing involved
    status, detail = _status(stack)
    assert status == "missed" and detail.startswith("missed run (due ")
    assert _health(stack)[0] == 503
    assert [(e["event"], e["kind"]) for e in stack.webhooks()] == [("alert", "missed")]
    stack.worker.tick()
    assert len(stack.webhooks()) == 1

    key2 = stack.key()
    stack.put(key2, 100)
    later = stack.uploaded(key2, 100, run_id="r2")
    later["next_run_at"] = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
    stack.post(later)
    stack.worker.verify(job_id)
    assert _status(stack) == ("ok", "ok")
    assert [(e["event"], e["kind"]) for e in stack.webhooks()] == [
        ("alert", "missed"),
        ("recovery", "missed"),
    ]


def test_listing_error_is_verification_failing_and_redacted(stack):
    def broken(endpoint, region, key_id, key, bucket, prefix):
        raise ListingError(f"listing failed: AccessDenied for key {key} ({key_id})")

    stack.worker.lister = broken
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    stack.worker.verify(stack.job_id())  # must not raise
    status, detail = _status(stack)
    assert status == "verification_failing"
    assert _health(stack)[0] == 503
    with stack.db() as s:
        check = s.scalar(select(BucketCheck))
        assert check.status == "failed"
        stored = " ".join(
            filter(
                None,
                [detail, check.detail, *(v.detail for v in s.scalars(select(Verification)))],
            )
        )
    assert SECRETS["BL_LIST_DAILY_KEY"] not in stored
    assert SECRETS["BL_LIST_DAILY_KEY_ID"] not in stored
    assert [e["kind"] for e in stack.webhooks()] == ["verification_failing"]


def test_bucket_without_a_list_key_is_verification_failing(stack):
    key = stack.key()
    stack.put(key, 100)
    payload = stack.uploaded(key, 100, run_id="r1")
    payload["bundle"]["uploads"][0]["bucket"] = "backups-other"
    stack.post(payload)
    stack.worker.verify(stack.job_id())
    assert _status(stack)[0] == "verification_failing"


def test_failed_run_and_awaiting_and_disabled(stack):
    token = stack.token("quiet")
    assert token
    assert _health(stack, "quiet") == (200, "awaiting first report")
    stack.worker.verify(stack.job_id("quiet"))
    assert _status(stack, "quiet") == ("awaiting", "awaiting first report")
    assert stack.client.get("/health").status_code == 200

    stack.post(
        stack.uploaded(
            "forgejo/daily/x", 1, run_id="rf", status="failed", bundle=None, error="boom"
        )
    )
    stack.worker.verify(stack.job_id())
    assert _health(stack) == (503, "last run failed: boom")
    code, body = (
        stack.client.get("/health").status_code,
        stack.client.get("/health").get_data(as_text=True),
    )
    assert code == 503 and "forgejo: last run failed: boom" in body and "quiet" not in body
    assert [e["kind"] for e in stack.webhooks()] == ["failed"]

    with stack.db() as s:
        s.scalar(select(Job).where(Job.slug == "forgejo")).enabled = False
        s.commit()
    stack.worker.verify(stack.job_id())
    assert _health(stack) == (200, "disabled")
    assert stack.client.get("/health").status_code == 200
    assert [e["event"] for e in stack.webhooks()] == ["alert", "recovery"]


def test_health_token(stack):
    stack.settings.environ["BL_HEALTH_TOKEN"] = SECRETS["BL_HEALTH_TOKEN"]
    assert stack.client.get("/health").status_code == 401
    assert stack.client.get("/health/jobs/forgejo").status_code == 401
    ok = stack.client.get("/health?token=" + SECRETS["BL_HEALTH_TOKEN"])
    assert ok.status_code == 200 and ok.get_data(as_text=True).strip() == "ok"
    header = {"Authorization": "Bearer " + SECRETS["BL_HEALTH_TOKEN"]}
    assert stack.client.get("/health/jobs/nope", headers=header).status_code == 404
    assert stack.client.get("/healthz").status_code == 200


def test_webhook_signature_covers_the_timestamp(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    stack.worker.verify(stack.job_id())
    stack.hide(key)
    stack.worker.verify(stack.job_id())
    path, headers, body = next(e for e in Capture.log if e[0] == "/hook")
    stamp = headers["X-Backup-Ledger-Timestamp"]
    assert abs(int(stamp) - time.time()) < 60
    secret = SECRETS["BL_WEBHOOK_SECRET"].encode()
    good = "sha256=" + hmac.new(secret, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(headers["X-Backup-Ledger-Signature"], good)
    old_style = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    assert headers["X-Backup-Ledger-Signature"] != old_style
    with stack.db() as s:
        ev = s.scalar(select(AlertEvent).where(AlertEvent.kind == "tamper"))
        assert ev.channel == "webhook 127.0.0.1" and ev.kind == "tamper" and ev.state == "failing"
        assert SECRETS["BL_WEBHOOK_SECRET"] not in (ev.detail or "")


def test_failed_delivery_is_retried_later(stack):
    Capture.code = 500
    stack.put(stack.key(), 1)
    stack.post(stack.uploaded("forgejo/daily/x", 1, run_id="rf", status="failed", bundle=None))
    stack.worker.verify(stack.job_id())
    with stack.db() as s:
        assert s.scalars(select(AlertStateRow)).all() == []  # not recorded as sent
        assert "send failed: HTTP 500" in s.scalar(select(AlertEvent)).detail
    Capture.code = 200
    stack.now_offset = timedelta(minutes=6)
    stack.worker.tick()
    assert [e["kind"] for e in stack.webhooks()][-1] == "failed"
    with stack.db() as s:
        assert s.scalar(select(AlertStateRow)).failing is True


def test_enqueue_is_debounced_and_hook_registered(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    job_id = stack.job_id()
    stack.worker.debounce = 30.0
    hooks.register(stack.worker.enqueue)
    try:
        hooks.on_report(job_id, 1)
        hooks.on_report(job_id, 1)
        assert stack.worker.run_due() == 0  # inside the debounce window
        assert _status(stack)[0] is None
        stack.worker.debounce = 0
        stack.worker._pending[job_id] = 0.0
        assert stack.worker.run_due() == 1
        assert _status(stack)[0] == "ok"
        assert stack.worker.run_due() == 0
    finally:
        hooks.register(None)


def test_tick_waits_for_a_report_that_is_not_yet_verified(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r1"))
    stack.worker.verify(stack.job_id())
    stack.post(stack.uploaded(stack.key(), 100, run_id="r2"))  # object never put: unverified
    stack.worker.tick()
    assert _status(stack)[0] == "ok"  # still the last verified state
    stack.worker.verify(stack.job_id())
    assert _status(stack)[0] == "not_verified"


def test_prune_history(stack):
    key = stack.key()
    stack.put(key, 100)
    stack.post(stack.uploaded(key, 100, run_id="r-old-upload"))
    stack.post(stack.unchanged("r-old-upload", key, 100))
    stack.post(stack.unchanged("r-old-upload", key, 100))
    stack.worker.verify(stack.job_id())
    long_ago = datetime.now(UTC) - timedelta(days=800)
    with stack.db() as s:
        job = s.scalar(select(Job))
        uploaded = s.scalar(select(Run).where(Run.run_id == "r-old-upload"))
        unchanged = s.scalars(select(Run).where(Run.status == "unchanged")).all()
        uploaded.received_at = long_ago
        unchanged[0].received_at = datetime.now(UTC) - timedelta(days=100)  # past 90 days
        s.add(AlertEvent(job_id=job.id, kind="failed", state="failing", sent_at=long_ago))
        s.add(Verification(job_id=job.id, tier="daily", checked_at=long_ago, status="verified"))
        s.add(BucketCheck(bucket=DAILY_B, checked_at=long_ago, status="ok"))
        # an old failed run nobody points at goes; the pinned old upload stays
        s.add(
            Run(
                job_id=job.id,
                run_id="r-old-failed",
                status="failed",
                api_revision=1,
                started_at=long_ago,
                received_at=long_ago,
            )
        )
        s.commit()
    with stack.db() as s:
        counts = prune_history(s, stack.settings, datetime.now(UTC))
        s.commit()
        remaining = {r.run_id for r in s.scalars(select(Run))}
    assert counts["unchanged_runs"] == 1
    assert counts["runs"] == 1  # the failed one; the upload is still pointed at
    assert "r-old-upload" in remaining and "r-old-failed" not in remaining
    assert counts["alert_events"] == 1
    assert counts["verifications"] >= 1 and counts["bucket_checks"] == 1
    assert len(remaining) == 2  # the upload and the recent unchanged run


DAILY_B = "backups-example-daily"
