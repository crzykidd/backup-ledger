"""The background worker: verification, status evaluation, alerts and history pruning.

One daemon thread in the server process (design §6.10). It never runs in request
threads; requests only enqueue a job id through ``hooks``. The server is a single
process (waitress with threads) because SQLite has one writer and these loops must not
run twice.

Loops, all in ``Worker.run``:

* every ``verify_interval`` every enabled job is verified; after a final report the job
  is verified once the per-job debounce (about 30 s) has passed;
* every minute every job's status is re-evaluated without listing (cheap), which is what
  notices a missed run;
* once a day (03:00 UTC) the history is pruned.

A listing error becomes ``verification_failing``; an unexpected error is logged and the
loop carries on. Nothing here ever deletes anything outside the server's own database.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.orm import Session, sessionmaker

from backup_ledger.server import alerting, audit, hooks
from backup_ledger.server.config import Settings
from backup_ledger.server.logic import verify as lv
from backup_ledger.server.logic._fmt import fmt_age
from backup_ledger.server.logic.alerts import AlertState, SendResult, evaluate_alerts
from backup_ledger.server.logic.listing import ListingError, list_versions
from backup_ledger.server.logic.schedule import (
    ScheduleInput,
    compute_grace,
    evaluate_schedule,
    interval_after,
)
from backup_ledger.server.logic.status import JobStatus, RunInfo, job_status
from backup_ledger.server.models import (
    AlertEvent,
    AlertStateRow,
    BucketCheck,
    Job,
    JobFinding,
    KnownMarker,
    Run,
    Verification,
)

log = logging.getLogger(__name__)

DEBOUNCE_S = 30.0
TICK_S = 60.0
STARTUP_DELAY_S = 5.0
PRUNE_HOUR_UTC = 3
RECENT_RUNS = timedelta(days=3)
MAX_WINDOW_RUNS = 500
OVERLAP_HISTORY = 20
SEND_RETRY = timedelta(minutes=5)  # after every channel failed, try again no sooner
TIER_ORDER = ("frequent", "daily", "weekly", "long")
FALLBACK_INTERVAL = timedelta(hours=24)

Lister = Callable[..., tuple[list, list]]
Sender = Callable[..., SendResult]


@dataclass
class _Cached:
    result: lv.VerifyResult
    computed_at: datetime


HIDE_MARKER_REASON = "tamper: hide marker"


def acknowledge_markers(db: Session, job: Job, *, actor: str, ip: str | None = None) -> int:
    """Mark every hide marker that is a current finding of ``job`` as known (audit-logged).

    Acknowledged markers stop being tamper findings. This is the operator saying "I did
    that" (or "I looked at it"). Markers matched to a lifecycle rule are not findings and
    are left alone. Returns how many markers were acknowledged.
    """
    now = datetime.now(UTC)
    shown = {
        (f.tier, f.object_key)
        for f in db.scalars(
            select(JobFinding).where(
                JobFinding.job_id == job.id, JobFinding.reason == HIDE_MARKER_REASON
            )
        )
    }
    rows = [
        r
        for r in db.scalars(
            select(KnownMarker).where(
                KnownMarker.job_id == job.id, KnownMarker.acknowledged_at.is_(None)
            )
        )
        if (r.tier, r.object_key) in shown
    ]
    for row in rows:
        row.acknowledged_at = now
        row.acknowledged_by = actor[:64]
    if rows:
        shown = ", ".join(f"{r.tier}:{r.object_key}" for r in rows[:5])
        more = f" (+{len(rows) - 5} more)" if len(rows) > 5 else ""
        audit.record(
            db,
            "finding.acknowledged",
            actor=actor,
            ip=ip,
            target=job.slug,
            detail=f"{len(rows)} hide marker(s): {shown}{more}",
        )
    return len(rows)


def prune_history(db: Session, settings: Settings, now: datetime) -> dict[str, int]:
    """Delete history past ``history:`` retention (design §6.7). Server database only.

    ``unchanged`` runs go after ``unchanged_days``; other runs after ``keep_days``, except
    a run a kept ``unchanged`` run points at and the runs a job's "last run / upload /
    change" fields name. Alert events go after ``keep_days``; verification and bucket
    check rows after ``unchanged_days``.
    """
    hist = settings.config.history
    unchanged_cut = now - timedelta(days=hist.unchanged_days)
    keep_cut = now - timedelta(days=hist.keep_days)
    counts: dict[str, int] = {}

    res = db.execute(delete(Run).where(Run.status == "unchanged", Run.received_at < unchanged_cut))
    counts["unchanged_runs"] = res.rowcount or 0
    db.flush()

    r2 = Run.__table__.alias("r2")
    referenced_by_kept = exists().where(r2.c.unchanged_since_run_pk == Run.id)
    pinned = (
        select(Job.id)
        .where(
            or_(
                Job.last_run_pk == Run.id,
                Job.last_upload_run_pk == Run.id,
                Job.last_change_run_pk == Run.id,
            )
        )
        .exists()
    )
    res = db.execute(
        delete(Run).where(
            Run.status != "unchanged",
            Run.received_at < keep_cut,
            ~referenced_by_kept,
            ~pinned,
        )
    )
    counts["runs"] = res.rowcount or 0
    counts["alert_events"] = (
        db.execute(delete(AlertEvent).where(AlertEvent.sent_at < keep_cut)).rowcount or 0
    )
    counts["verifications"] = (
        db.execute(delete(Verification).where(Verification.checked_at < unchanged_cut)).rowcount
        or 0
    )
    counts["bucket_checks"] = (
        db.execute(delete(BucketCheck).where(BucketCheck.checked_at < unchanged_cut)).rowcount or 0
    )
    return counts


class Worker:
    def __init__(
        self,
        settings: Settings,
        sessions: sessionmaker[Session],
        *,
        lister: Lister = list_versions,
        sender: Sender | None = None,
        clock: Callable[[], datetime] | None = None,
        debounce: float = DEBOUNCE_S,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.lister = lister
        self.sender = sender
        self.clock = clock or (lambda: datetime.now(UTC))
        self.debounce = debounce
        self._pending: dict[int, float] = {}  # job id -> monotonic time it becomes due
        self._cache: dict[int, _Cached] = {}
        self._retry_after: dict[tuple[int, str], datetime] = {}
        self._lock = threading.Lock()  # guards _pending
        self._work = threading.RLock()  # one evaluation at a time
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_prune_day: str | None = None

    # --- lifecycle ---------------------------------------------------------------------

    def start(self) -> None:
        hooks.register(self.enqueue)
        self._thread = threading.Thread(target=self.run, name="bl-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        hooks.register(None)
        if self._thread is not None:
            self._thread.join(timeout=10)

    def enqueue(self, job_id: int) -> None:
        """Queue a verification for ``job_id`` after the debounce (never blocks)."""
        with self._lock:
            self._pending.setdefault(job_id, time.monotonic() + self.debounce)

    def run(self) -> None:
        interval = float(self.settings.config.defaults.verify_interval)
        next_sweep = time.monotonic() + STARTUP_DELAY_S
        next_tick = time.monotonic() + STARTUP_DELAY_S + 10
        while not self._stop.wait(1.0):
            mono = time.monotonic()
            try:
                if mono >= next_sweep:
                    next_sweep = mono + interval
                    self.verify_all()
                self.run_due(mono)
                if mono >= next_tick:
                    next_tick = mono + TICK_S
                    self.tick()
                self.maybe_prune()
            except Exception:
                log.exception("background worker iteration failed")

    def run_due(self, mono: float | None = None) -> int:
        mono = time.monotonic() if mono is None else mono
        with self._lock:
            due = [j for j, t in self._pending.items() if t <= mono]
            for j in due:
                del self._pending[j]
        for job_id in due:
            try:
                self.verify(job_id)
            except Exception:
                log.exception("verification of job %s failed", job_id)
        return len(due)

    def maybe_prune(self) -> None:
        now = self.clock()
        day = now.strftime("%Y-%m-%d")
        if now.hour == PRUNE_HOUR_UTC and self._last_prune_day != day:
            self._last_prune_day = day
            self.prune()

    # --- jobs --------------------------------------------------------------------------

    def verify_all(self) -> None:
        with self.sessions() as s:
            ids = list(s.scalars(select(Job.id)))
        for job_id in ids:
            try:
                self.verify(job_id)
            except Exception:
                log.exception("verification of job %s failed", job_id)

    def tick(self) -> None:
        """Re-evaluate every job's status without listing (finds missed runs)."""
        with self.sessions() as s:
            for job in s.scalars(select(Job)).all():
                with self._work:
                    cached = self._cache.get(job.id)
                    if job.first_seen_at is not None and job.enabled:
                        if cached is None:
                            continue  # not verified since start; verify() will do it
                        newest = job.last_final_report_at
                        if newest is not None and newest > cached.computed_at:
                            continue  # a report is waiting for its verification
                    self.evaluate(s, job, cached.result if cached else None, self.clock())
                    s.commit()

    def prune(self) -> dict[str, int]:
        with self._work, self.sessions() as s:
            counts = prune_history(s, self.settings, self.clock())
            s.commit()
        log.info("history pruned: %s", counts)
        return counts

    # --- verification ------------------------------------------------------------------

    def _job_enabled(self, job: Job) -> bool:
        override = self.settings.config.jobs.get(job.slug)
        return bool(job.enabled and not (override and override.enabled is False))

    def _schedule_interval(self, job: Job, now: datetime) -> timedelta:
        override = self.settings.config.jobs.get(job.slug)
        cron = (override.schedule_override if override else None) or job.schedule
        if not cron:
            return FALLBACK_INTERVAL
        try:
            return interval_after(cron, now, ZoneInfo(job.timezone or "UTC"))
        except Exception:
            return FALLBACK_INTERVAL

    def _grace(self, job: Job, interval: timedelta) -> timedelta:
        override = self.settings.config.jobs.get(job.slug)
        fixed = (
            timedelta(seconds=override.grace) if override and override.grace is not None else None
        )
        return compute_grace(interval, None, fixed)

    def _window_runs(self, s: Session, job: Job, now: datetime) -> list[Run]:
        """Recent runs plus the runs the newest ``unchanged`` run points at (§6.3)."""
        recent = list(
            s.scalars(
                select(Run)
                .where(Run.job_id == job.id, Run.received_at >= now - RECENT_RUNS)
                .order_by(Run.received_at.desc(), Run.id.desc())
                .limit(MAX_WINDOW_RUNS)
            )
        )
        have = {r.id for r in recent}
        extra: list[int] = []
        newest_unchanged = next((r for r in recent if r.status == "unchanged"), None)
        if newest_unchanged is None and job.last_run_pk:
            last = s.get(Run, job.last_run_pk)
            if last is not None and last.status == "unchanged":
                newest_unchanged = last
                extra.append(last.id)
        if newest_unchanged is not None and newest_unchanged.unchanged_since_run_pk:
            extra.append(newest_unchanged.unchanged_since_run_pk)
        if job.last_upload_run_pk:
            extra.append(job.last_upload_run_pk)
        for pk in extra:
            if pk not in have:
                run = s.get(Run, pk)
                if run is not None:
                    recent.append(run)
                    have.add(pk)
        return recent

    @staticmethod
    def _reported(run: Run) -> lv.ReportedRun:
        own = tuple(
            lv.UploadRef(u.tier, u.bucket, u.object_key, u.bytes)
            for u in run.uploads
            if not u.is_reference
        )
        since = None
        if run.status == "unchanged" and run.unchanged_since_run_id:
            refs = tuple(
                lv.UploadRef(u.tier, u.bucket, u.object_key, u.bytes)
                for u in run.uploads
                if u.is_reference
            )
            since = lv.UnchangedSince(run.unchanged_since_run_id, refs, run.unchanged_since_bytes)
        return lv.ReportedRun(run.run_id, run.status, run.received_at, own, run.content_hash, since)

    def _list_tier(self, job: Job, tier: str, bucket: str) -> lv.TierListing:
        cfg = next((b for b in self.settings.config.buckets if b.name == bucket), None)
        key_id = key = ""
        if cfg is not None:
            key_id = self.settings.environ.get(cfg.key_id_env, "")
            key = self.settings.environ.get(cfg.key_env, "")
        if cfg is None or not key_id or not key:
            return lv.TierListing(tier, bucket, error="no list key configured for this bucket")
        rule = self.settings.config.lifecycle_for(job.slug, tier, bucket)
        lifecycle = (
            lv.LifecycleRule(timedelta(seconds=rule[0]), timedelta(seconds=rule[1]))
            if rule
            else None
        )
        try:
            versions, markers = self.lister(
                cfg.endpoint, cfg.region or "", key_id, key, bucket, f"{job.slug}/{tier}/"
            )
        except ListingError as exc:
            return lv.TierListing(tier, bucket, error=alerting.redact(str(exc), self.settings))
        except Exception as exc:  # noqa: BLE001 - a listing problem must never end the loop
            return lv.TierListing(tier, bucket, error=f"listing failed: {type(exc).__name__}")
        return lv.TierListing(tier, bucket, tuple(versions), tuple(markers), lifecycle=lifecycle)

    def verify(self, job_id: int) -> JobStatus | None:
        """List, verify and evaluate one job. Returns its new status."""
        with self._work, self.sessions() as s:
            job = s.get(Job, job_id)
            if job is None:
                return None
            now = self.clock()
            if job.first_seen_at is None or not self._job_enabled(job):
                self._cache.pop(job.id, None)
                status = self.evaluate(s, job, None, now)
                s.commit()
                return status

            interval = self._schedule_interval(job, now)
            grace = self._grace(job, interval)
            cap = timedelta(seconds=self.settings.config.defaults.max_upload_age_limit)
            reported = timedelta(seconds=job.max_upload_age_s) if job.max_upload_age_s else None
            effective = lv.effective_max_upload_age(reported, cap)
            names = sorted(
                (t.tier for t in job.tiers),
                key=lambda t: TIER_ORDER.index(t) if t in TIER_ORDER else 99,
            )
            specs = lv.tier_specs(names, effective, interval)
            for tier_row in job.tiers:
                spec = next(sp for sp in specs if sp.name == tier_row.tier)
                tier_row.expected_interval_s = int(spec.upload_interval.total_seconds())
            runs = self._window_runs(s, job, now)
            reported_runs = tuple(self._reported(r) for r in runs)
            known = frozenset(
                s.scalars(
                    select(KnownMarker.version_id).where(
                        KnownMarker.job_id == job.id, KnownMarker.acknowledged_at.is_not(None)
                    )
                )
            )
            targets = [(t.tier, t.bucket) for t in job.tiers if t.bucket]
            s.commit()  # release the database while listing over the network

            listings = tuple(self._list_tier(job, tier, bucket) for tier, bucket in targets)
            now = self.clock()
            result = lv.verify_job(
                lv.VerifyInput(
                    tiers=specs,
                    runs=reported_runs,
                    listings=listings,
                    now=now,
                    grace=grace,
                    max_upload_age=effective,
                    known_marker_ids=known,
                    size_anomaly_factor=self.settings.config.size_anomaly_factor_for(job.slug),
                )
            )
            self._store(s, job, runs, listings, result, now)
            self._cache[job.id] = _Cached(result, now)
            status = self.evaluate(s, job, result, now)
            s.commit()
            return status

    def _store(
        self,
        s: Session,
        job: Job,
        runs: list[Run],
        listings: tuple[lv.TierListing, ...],
        result: lv.VerifyResult,
        now: datetime,
    ) -> None:
        by_run_id = {r.run_id: r for r in runs}
        for rv in result.runs:
            run = by_run_id.get(rv.run_id)
            if run is not None and rv.verdict != lv.NOT_APPLICABLE:
                run.verify_status = rv.verdict
                run.verify_detail = alerting.redact(rv.detail, self.settings) or None
                run.verified_at = now

        # markers seen in the listings; acknowledged ones come back as `known`
        seen = {
            (m.tier, m.version_id)
            for m in s.scalars(select(KnownMarker).where(KnownMarker.job_id == job.id))
        }
        for item in listings:
            for m in item.markers:
                if (item.tier, m.version_id) not in seen:
                    seen.add((item.tier, m.version_id))
                    s.add(
                        KnownMarker(
                            job_id=job.id,
                            tier=item.tier,
                            object_key=m.key,
                            version_id=m.version_id,
                            marker_at=m.last_modified,
                            first_seen_at=now,
                        )
                    )

        s.execute(delete(JobFinding).where(JobFinding.job_id == job.id))
        for f in (*result.tamper_findings, *result.warnings):  # warnings: kind "anomaly"
            s.add(
                JobFinding(
                    job_id=job.id,
                    kind=f.kind,
                    reason=f.reason,
                    tier=f.tier,
                    object_key=f.key,
                    found_at=f.at,
                    recorded_at=now,
                )
            )

        ages = {a.tier: a for a in result.tier_ages}
        claim_tiers = {
            t.tier: t for t in (result.latest_claim.tiers if result.latest_claim else ())
        }
        keyed_runs = {u.object_key: r.id for r in runs for u in r.uploads if not u.is_reference}
        acknowledged = {
            k
            for k in s.scalars(
                select(KnownMarker.version_id).where(
                    KnownMarker.job_id == job.id, KnownMarker.acknowledged_at.is_not(None)
                )
            )
        }
        for item in listings:
            age = ages.get(item.tier)
            tier_findings = [f for f in result.tamper_findings if f.tier == item.tier]
            if item.error:
                status, detail = "failed", item.error
            elif tier_findings:
                status, detail = lv.TAMPER, tier_findings[0].reason
            elif claim_tiers.get(item.tier) and claim_tiers[item.tier].verdict in (
                lv.TAMPER,
                lv.NOT_VERIFIED,
            ):
                status, detail = claim_tiers[item.tier].verdict, claim_tiers[item.tier].detail
            elif age is not None and age.exceeded:
                stale = (
                    result.latest_claim is not None and result.latest_claim.status == "unchanged"
                )
                status = "stale" if stale and age.age is not None else lv.NOT_VERIFIED
                detail = (
                    f"newest object {fmt_age(age.age)} old" if age.age is not None else "no object"
                )
            else:
                warned = [w for w in result.warnings if w.tier == item.tier]
                status, detail = lv.VERIFIED, warned[0].reason if warned else ""
            newest = next(
                (v for v in item.versions if age and v.key == age.newest_key and v.is_latest), None
            )
            s.add(
                Verification(
                    job_id=job.id,
                    tier=item.tier,
                    checked_at=now,
                    newest_key=age.newest_key if age else None,
                    newest_bytes=newest.size if newest else None,
                    newest_at=age.newest_at if age else None,
                    matched_run_pk=keyed_runs.get(age.newest_key)
                    if age and age.newest_key
                    else None,
                    hide_markers=sum(
                        1
                        for m in item.markers
                        if m.version_id not in acknowledged
                        and (item.tier, m.version_id) not in result.lifecycle_markers
                    ),
                    lifecycle_hides=sum(
                        1
                        for m in item.markers
                        if (item.tier, m.version_id) in result.lifecycle_markers
                    ),
                    unknown_objects=sum(
                        1 for f in tier_findings if f.detail == "unreported object"
                    ),
                    status=status,
                    detail=alerting.redact(detail, self.settings)[:1000] or None,
                )
            )
        for bucket in dict.fromkeys(item.bucket for item in listings):
            errors = [item.error for item in listings if item.bucket == bucket and item.error]
            s.add(
                BucketCheck(
                    bucket=bucket,
                    checked_at=now,
                    status="failed" if errors else "ok",
                    detail=alerting.redact(errors[0], self.settings)[:1000] if errors else None,
                )
            )

    # --- status and alerts -------------------------------------------------------------

    def _schedule(self, s: Session, job: Job, now: datetime) -> ScheduleInput:
        override = self.settings.config.jobs.get(job.slug)
        counts = tuple(
            s.scalars(
                select(Run.overlaps)
                .where(Run.job_id == job.id, Run.status.in_(("uploaded", "unchanged", "failed")))
                .order_by(Run.received_at.desc(), Run.id.desc())
                .limit(OVERLAP_HISTORY)
            )
        )
        return ScheduleInput(
            now=now,
            timezone=job.timezone or "UTC",
            report_schedule=job.schedule,
            report_next_run_at=job.next_run_at,
            last_report_at=job.last_final_report_at,
            tracking_since=job.first_seen_at or job.created_at,
            schedule_override=override.schedule_override if override else None,
            grace_override=(
                timedelta(seconds=override.grace)
                if override and override.grace is not None
                else None
            ),
            overlap_counts=counts,
            overlap_alert_after=self.settings.config.defaults.overlap_alert_after,
        )

    def evaluate(
        self, s: Session, job: Job, verify: lv.VerifyResult | None, now: datetime
    ) -> JobStatus:
        """Compute the job's status, store it and run the alert state machine."""
        latest = s.get(Run, job.last_run_pk) if job.last_run_pk else None
        latest_info = (
            RunInfo(latest.status, latest.received_at, latest.error)
            if latest is not None and latest.status != "running"
            else None
        )
        schedule = evaluate_schedule(self._schedule(s, job, now))
        status = job_status(
            now=now,
            latest_run=latest_info,
            verify=verify,
            schedule=schedule,
            enabled=self._job_enabled(job),
        )
        if job.status != status.state:
            job.status_changed_at = now
        job.status = status.state
        job.status_detail = alerting.redact(status.reason, self.settings)
        self._alerts(s, job, status, now)
        return status

    def _alerts(self, s: Session, job: Job, status: JobStatus, now: datetime) -> None:
        rows = {
            r.kind: r
            for r in s.scalars(select(AlertStateRow).where(AlertStateRow.job_id == job.id))
        }
        previous = {k: AlertState(r.failing, r.last_sent_at, r.reason) for k, r in rows.items()}
        realert = timedelta(seconds=self.settings.config.defaults.realert_interval)
        actions, new_states = evaluate_alerts(job.slug, previous, status, now, realert)
        channels = alerting.build_channels(self.settings)
        for action in actions:
            key = (job.id, action.kind)
            if self._retry_after.get(key, now) > now:
                self._revert(new_states, previous, action.kind)
                continue
            results = alerting.deliver(
                s, self.settings, action, job.id, channels=channels, sender=self.sender
            )
            if results and not any(r.ok for r in results):
                self._retry_after[key] = now + SEND_RETRY
                self._revert(new_states, previous, action.kind)
            else:
                self._retry_after.pop(key, None)
        for kind, state in new_states.items():
            row = rows.get(kind)
            if row is None:
                row = AlertStateRow(job_id=job.id, kind=kind)
                s.add(row)
            row.failing = state.failing
            row.last_sent_at = state.last_sent_at
            row.reason = alerting.redact(state.reason, self.settings)

    @staticmethod
    def _revert(
        new_states: dict[str, AlertState], previous: dict[str, AlertState], kind: str
    ) -> None:
        """Every channel failed: keep the old state so the next evaluation sends again."""
        if kind in previous:
            new_states[kind] = previous[kind]
        else:
            new_states.pop(kind, None)
