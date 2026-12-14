"""Storing a validated report (design §5.4): idempotent on ``(job, run_id)``."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from backup_ledger.common.redaction import redact_error
from backup_ledger.common.report_schema import FINAL_STATUSES, Report, ReportedUpload
from backup_ledger.server.models import (
    Job,
    JobTier,
    Run,
    RunOverlap,
    RunSource,
    RunUpload,
    utcnow,
)

TIER_ORDER = ("frequent", "daily", "weekly", "long")


@dataclass
class IngestResult:
    http_status: int  # 201 created, 200 updated or repeated, 409 conflicting final status
    run: Run | None
    changed: bool
    message: str


def _uploads(uploads: list[ReportedUpload], *, reference: bool) -> list[RunUpload]:
    return [
        RunUpload(
            tier=u.tier,
            bucket=u.bucket,
            object_key=u.object_key,
            etag=u.etag,
            bytes=u.bytes,
            is_reference=reference,
        )
        for u in uploads
    ]


def _fill_run(db: Session, run: Run, job: Job, report: Report) -> None:
    now = utcnow()
    run.status = report.status
    run.host = report.host
    run.agent_version = report.agent_version
    run.api_revision = report.api_revision
    run.recipe = report.recipe
    run.started_at = report.started_at
    run.ended_at = report.ended_at
    run.next_run_at = report.next_run_at
    run.content_hash = report.content_hash
    run.overlaps = report.overlap_count
    run.error = redact_error(report.error, []) if report.error else None
    run.updated_at = now
    run.bytes = report.bundle.bytes if report.bundle else None
    run.uploads.clear()
    run.sources.clear()
    if report.bundle:
        run.uploads.extend(_uploads(report.bundle.uploads, reference=False))
    if report.status != "unchanged":
        run.sources.extend(
            RunSource(name=s.name, type=s.type, status=s.status, bytes=s.bytes, files=s.files)
            for s in report.sources
        )
    since = report.unchanged_since if report.status == "unchanged" else None
    if since is not None:
        run.unchanged_since_run_id = since.run_id
        run.unchanged_since_uploaded_at = since.uploaded_at
        run.unchanged_since_bytes = since.bytes
        run.unchanged_since_run_pk = db.scalar(
            select(Run.id).where(Run.job_id == job.id, Run.run_id == since.run_id)
        )
        run.uploads.extend(_uploads(since.uploads, reference=True))
    else:
        run.unchanged_since_run_id = None
        run.unchanged_since_uploaded_at = None
        run.unchanged_since_bytes = None
        run.unchanged_since_run_pk = None


def _sync_tiers(job: Job, report: Report) -> None:
    buckets: dict[str, str] = {}
    if report.bundle:
        buckets.update({u.tier: u.bucket for u in report.bundle.uploads})
    if report.unchanged_since:
        for u in report.unchanged_since.uploads:
            buckets.setdefault(u.tier, u.bucket)
    wanted = list(dict.fromkeys(report.tiers))
    if not wanted:
        return
    finest = min(wanted, key=lambda t: TIER_ORDER.index(t) if t in TIER_ORDER else 99)
    existing = {t.tier: t for t in job.tiers}
    for tier in wanted:
        row = existing.pop(tier, None)
        if row is None:
            row = JobTier(tier=tier)
            job.tiers.append(row)
        if tier in buckets:
            row.bucket = buckets[tier]
        row.is_finest = tier == finest
    for row in existing.values():
        job.tiers.remove(row)


def _update_job(db: Session, job: Job, run: Run, report: Report) -> None:
    now = utcnow()
    job.last_report_at = now
    if job.first_seen_at is None:
        job.first_seen_at = now
    job.schedule = report.schedule
    job.timezone = report.timezone
    if report.next_run_at is not None:
        job.next_run_at = report.next_run_at
    job.recipe = report.recipe
    job.host = report.host
    job.agent_version = report.agent_version
    job.api_revision = report.api_revision
    if report.upload is not None:
        job.skip_unchanged = report.upload.skip_unchanged
        job.max_upload_age_s = report.upload.max_upload_age
    _sync_tiers(job, report)
    if not report.is_final:
        return
    job.last_final_report_at = now
    job.last_run_pk = run.id
    job.consecutive_overlaps = report.overlap_count
    for tick in report.overlap_ticks:
        db.add(RunOverlap(job_id=job.id, tick_at=tick, reported_in_run_pk=run.id))
    if report.status == "uploaded":
        previous = db.get(Run, job.last_upload_run_pk) if job.last_upload_run_pk else None
        if previous is None or previous.content_hash != run.content_hash:
            job.last_change_run_pk = run.id
        job.last_upload_run_pk = run.id


def ingest(db: Session, job: Job, report: Report) -> IngestResult:
    """Create or update the run for ``report``. The caller commits."""
    existing = db.scalar(select(Run).where(Run.job_id == job.id, Run.run_id == report.run_id))
    if existing is None:
        run = Run(job_id=job.id, run_id=report.run_id, received_at=utcnow())
        db.add(run)
        _fill_run(db, run, job, report)
        db.flush()
        _update_job(db, job, run, report)
        return IngestResult(201, run, True, "created")
    if existing.status in FINAL_STATUSES:
        if report.status == "running" or report.status == existing.status:
            return IngestResult(200, existing, False, "already recorded")
        return IngestResult(409, existing, False, f"run already final as {existing.status!r}")
    # existing is `running`: a repeat `running` or the final report.
    _fill_run(db, existing, job, report)
    db.flush()
    _update_job(db, job, existing, report)
    return IngestResult(200, existing, True, "updated")
