"""The status pages (design §6.2): jobs, job and run detail, buckets, alerts.

Server-rendered, read-only except for two admin actions (acknowledge hide markers,
send a test alert). No page shows a secret, a token, a list key or an object's content.
"""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import islice
from typing import Any

from flask import abort, current_app, redirect, request, url_for
from sqlalchemy import select

from backup_ledger.server import alerting, audit, hooks
from backup_ledger.server.app import get_db
from backup_ledger.server.health import stored_status
from backup_ledger.server.logic import alerts as logic_alerts
from backup_ledger.server.logic._fmt import fmt_age
from backup_ledger.server.logic.schedule import ScheduleInput, expected_next_run
from backup_ledger.server.logic.status import AWAITING, DISABLED, OK, PRECEDENCE
from backup_ledger.server.logic.verify import KIND_ANOMALY
from backup_ledger.server.models import (
    AlertEvent,
    BucketCheck,
    Job,
    JobFinding,
    Run,
    Verification,
)
from backup_ledger.server.ui import _page, actor, admin_required, bp, client_ip
from backup_ledger.server.worker import HIDE_MARKER_REASON, acknowledge_markers

PAGE_SIZE = 50
TIER_ORDER = ("frequent", "daily", "weekly", "long")


# --- template helpers -----------------------------------------------------------------


@bp.app_template_filter("dt")
def _dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else "-"


@bp.app_template_filter("ago")
def _ago(value: datetime | None) -> str:
    if value is None:
        return "-"
    delta = datetime.now(UTC) - value
    if delta.total_seconds() < 0:
        return "in " + fmt_age(-delta)
    return fmt_age(delta) + " ago"


@bp.app_template_filter("size")
def _size(value: int | None) -> str:
    if value is None:
        return "-"
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return str(value)


@bp.app_template_filter("short")
def _short(value: str | None) -> str:
    return (value or "")[:8]


@bp.app_template_filter("badge")
def _badge(state: str | None) -> str:
    if state in (OK,):
        return "ok"
    if state in (AWAITING, DISABLED, None, "pending"):
        return "muted"
    return "bad"


def _settings():
    return current_app.extensions["bl_settings"]


def _rank(state: str, warned: bool = False) -> int:
    if state in PRECEDENCE:
        return PRECEDENCE.index(state)
    if state == OK and warned:
        return 39  # ok with a size warning: listed before plain ok
    return {"pending": 20, AWAITING: 30, OK: 40, DISABLED: 50}.get(state, 25)


def _verified_text(run: Run | None) -> tuple[str, str]:
    """``(text, css)`` for the "verified" column from the latest final run."""
    if run is None or run.status == "failed":
        return "-", "muted"
    if run.verify_status is None:
        return "pending", "muted"
    when = run.verified_at
    age = f" {_ago(when)}" if when else ""
    if run.verify_status == "verified":
        return f"verified{age}", "ok"
    return f"{run.verify_status}{age}", "bad"


def next_due(job: Job) -> datetime | None:
    override = _settings().config.jobs.get(job.slug)
    return expected_next_run(
        ScheduleInput(
            now=datetime.now(UTC),
            timezone=job.timezone or "UTC",
            report_schedule=job.schedule,
            report_next_run_at=job.next_run_at,
            last_report_at=job.last_final_report_at,
            tracking_since=job.first_seen_at or job.created_at,
            schedule_override=override.schedule_override if override else None,
        )
    )


# --- jobs (home) ----------------------------------------------------------------------


@bp.get("/")
def jobs():
    db = get_db()
    rows = db.scalars(select(Job)).all()
    pks = {
        pk
        for j in rows
        for pk in (j.last_run_pk, j.last_upload_run_pk, j.last_change_run_pk)
        if pk is not None
    }
    runs = {r.id: r for r in db.scalars(select(Run).where(Run.id.in_(pks)))} if pks else {}
    warnings: dict[int, list[str]] = {}
    for f in db.scalars(select(JobFinding).where(JobFinding.kind == KIND_ANOMALY)):
        warnings.setdefault(f.job_id, []).append(f.reason)
    items = []
    for job in rows:
        st = stored_status(job)
        last = runs.get(job.last_run_pk) if job.last_run_pk else None
        upload = runs.get(job.last_upload_run_pk) if job.last_upload_run_pk else None
        change = runs.get(job.last_change_run_pk) if job.last_change_run_pk else None
        verified, verified_css = _verified_text(last)
        warned = warnings.get(job.id, [])
        items.append(
            {
                "job": job,
                "state": st.state,
                "reason": st.reason,
                "css": _badge(st.state),
                "last_result": "missed" if st.state == "missed" else (last.status if last else "-"),
                "last": last,
                "change": change,
                "upload": upload,
                "verified": verified,
                "verified_css": verified_css,
                "next_due": next_due(job) if job.enabled and job.first_seen_at else None,
                "size": upload.bytes if upload else None,
                "warning": "; ".join(warned),
                "rank": _rank(st.state, bool(warned)) if job.enabled else _rank(DISABLED),
            }
        )
    items.sort(key=lambda i: (i["rank"], i["job"].slug))
    return _page("jobs.html", items=items)


# --- job detail -----------------------------------------------------------------------


def _job_or_404(slug: str) -> Job:
    job = get_db().scalar(select(Job).where(Job.slug == slug))
    if job is None:
        abort(404)
    return job


def _iter_groups(db, job: Job):
    """Run history newest first; consecutive ``unchanged`` runs come as one group."""
    query = (
        select(Run)
        .where(Run.job_id == job.id)
        .order_by(Run.started_at.desc(), Run.id.desc())
        .execution_options(yield_per=500)
    )
    current: list[Run] = []
    for run in db.scalars(query):
        if run.status == "unchanged" and current and current[0].status == "unchanged":
            current.append(run)
            continue
        if current:
            yield current
        current = [run]
    if current:
        yield current


def history_groups(db, job: Job, page: int) -> tuple[list[dict[str, Any]], bool]:
    """One page of run history, and whether another page follows."""
    skip = (page - 1) * PAGE_SIZE
    chunk = list(islice(_iter_groups(db, job), skip, skip + PAGE_SIZE + 1))
    groups = []
    for runs in chunk[:PAGE_SIZE]:
        statuses = {r.verify_status or "pending" for r in runs}
        groups.append(
            {
                "run": runs[0],
                "count": len(runs),
                "collapsed": runs[0].status == "unchanged",
                "first": runs[-1].started_at,
                "last": runs[0].started_at,
                "verify": "verified" if statuses == {"verified"} else ", ".join(sorted(statuses)),
                "ref": runs[0].unchanged_since_run_id,
            }
        )
    return groups, len(chunk) > PAGE_SIZE


@bp.get("/jobs/<slug>")
def job_detail(slug: str):
    db = get_db()
    job = _job_or_404(slug)
    st = stored_status(job)
    page = max(1, request.args.get("page", 1, type=int) or 1)
    groups, more = history_groups(db, job, page)
    tiers = sorted(job.tiers, key=lambda t: TIER_ORDER.index(t.tier) if t.tier in TIER_ORDER else 9)
    verifications = {
        t.tier: db.scalars(
            select(Verification)
            .where(Verification.job_id == job.id, Verification.tier == t.tier)
            .order_by(Verification.checked_at.desc(), Verification.id.desc())
            .limit(10)
        ).all()
        for t in tiers
    }
    rows = db.scalars(select(JobFinding).where(JobFinding.job_id == job.id)).all()
    findings = [f for f in rows if f.kind != KIND_ANOMALY]
    warnings = [f for f in rows if f.kind == KIND_ANOMALY]
    pending_markers = sum(1 for f in findings if f.reason == HIDE_MARKER_REASON)
    source_run = db.get(Run, job.last_upload_run_pk) if job.last_upload_run_pk else None
    base = _settings().base_url or request.host_url.rstrip("/")
    override = _settings().config.jobs.get(job.slug)
    return _page(
        "job_detail.html",
        job=job,
        state=st.state,
        reason=st.reason,
        css=_badge(st.state),
        tiers=tiers,
        verifications=verifications,
        findings=findings,
        warnings=warnings,
        pending_markers=pending_markers or 0,
        source_run=source_run,
        groups=groups,
        page=page,
        more=more,
        next_due=next_due(job) if job.enabled and job.first_seen_at else None,
        health_url=f"{base}/health/jobs/{job.slug}",
        override=override,
    )


@bp.post("/jobs/<slug>/acknowledge")
@admin_required
def job_acknowledge(slug: str):
    db = get_db()
    job = _job_or_404(slug)
    acknowledge_markers(db, job, actor=actor(), ip=client_ip())
    db.commit()
    hooks.request_verify(job.id)
    return redirect(url_for("ui.job_detail", slug=slug))


# --- run detail -----------------------------------------------------------------------


@bp.get("/runs/<int:pk>")
def run_detail(pk: int):
    db = get_db()
    run = db.get(Run, pk)
    if run is None:
        abort(404)
    job = db.get(Job, run.job_id)
    own = [u for u in run.uploads if not u.is_reference]
    refs = [u for u in run.uploads if u.is_reference]
    reference = db.get(Run, run.unchanged_since_run_pk) if run.unchanged_since_run_pk else None
    return _page(
        "run_detail.html",
        run=run,
        job=job,
        own=own,
        refs=refs,
        reference=reference,
        sources=sorted(run.sources, key=lambda s: s.name),
    )


# --- buckets --------------------------------------------------------------------------


@bp.get("/buckets")
def buckets():
    db = get_db()
    settings = _settings()
    rows = []
    for cfg in settings.config.buckets:
        key_id = settings.environ.get(cfg.key_id_env, "")
        check = db.scalar(
            select(BucketCheck)
            .where(BucketCheck.bucket == cfg.name)
            .order_by(BucketCheck.checked_at.desc(), BucketCheck.id.desc())
            .limit(1)
        )
        rows.append(
            {
                "cfg": cfg,
                "key_hint": f"…{key_id[-4:]}"
                if len(key_id) >= 8
                else ("set" if key_id else "not set"),
                "key_set": bool(settings.environ.get(cfg.key_env)),
                "check": check,
            }
        )
    return _page("buckets.html", buckets=rows)


# --- alerts ---------------------------------------------------------------------------


@bp.get("/alerts")
def alerts():
    db = get_db()
    channels = alerting.build_channels(_settings())
    events = db.execute(
        select(AlertEvent, Job.slug)
        .join(Job, Job.id == AlertEvent.job_id, isouter=True)
        .order_by(AlertEvent.sent_at.desc(), AlertEvent.id.desc())
        .limit(100)
    ).all()
    return _page(
        "alerts.html",
        channels=[
            {"name": c.name, "kind": type(c).__name__.removesuffix("Channel").lower()}
            for c in channels
        ],
        events=events,
        sent=request.args.get("sent"),
    )


@bp.post("/alerts/test")
@admin_required
def alerts_test():
    db = get_db()
    settings = _settings()
    now = datetime.now(UTC)
    action = logic_alerts.AlertAction(
        logic_alerts.EVENT_TEST, "test", "test", "test", "test alert from backup-ledger-server", now
    )
    results = alerting.deliver(db, settings, action, None)
    audit.record(
        db,
        "alerts.test",
        actor=actor(),
        ip=client_ip(),
        detail=f"{sum(r.ok for r in results)} of {len(results)} channel(s) ok",
    )
    db.commit()
    if not results:
        outcome = "none"
    elif all(r.ok for r in results):
        outcome = "ok"
    else:
        outcome = "failed"
    return redirect(url_for("ui.alerts", sent=outcome))
