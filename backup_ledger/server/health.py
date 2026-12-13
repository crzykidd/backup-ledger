"""Liveness (``/healthz``) and the health endpoints (design §6.5).

``/health`` and ``/health/jobs/<job>`` report the status the background worker stored,
as plain text. They are exempt from session auth; ``BL_HEALTH_TOKEN`` (when set) is
their only guard.
"""

from __future__ import annotations

import hmac

from flask import Blueprint, Response, current_app, request
from sqlalchemy import select

from backup_ledger.server import db
from backup_ledger.server.api import bearer_token
from backup_ledger.server.app import get_db
from backup_ledger.server.logic.health import job_health, overall_health
from backup_ledger.server.logic.status import AWAITING, DISABLED, JobStatus
from backup_ledger.server.models import Job

bp = Blueprint("health", __name__)


def _text(body: str, status: int) -> Response:
    return Response(body + "\n", status=status, mimetype="text/plain")


def health_token_ok() -> bool:
    """True when no health token is configured, or the request carries it."""
    expected = current_app.extensions["bl_settings"].health_token
    if not expected:
        return True
    presented = request.args.get("token") or bearer_token() or ""
    return hmac.compare_digest(presented.encode(), expected.encode())


@bp.get("/healthz")
def healthz():
    if db.ping(current_app.extensions["bl_engine"]):
        return _text("ok", 200)
    return _text("database unavailable", 503)


def stored_status(job: Job) -> JobStatus:
    """The status the worker last stored for ``job`` (see ``worker.Worker.evaluate``)."""
    if not job.enabled:
        return JobStatus(DISABLED, "disabled")
    if job.first_seen_at is None:
        return JobStatus(AWAITING, "awaiting first report")
    if not job.status:
        return JobStatus("pending", "pending first verification")
    return JobStatus(job.status, job.status_detail or job.status, job.status_changed_at)


@bp.get("/health")
def health():
    if not health_token_ok():
        return _text("missing or invalid health token", 401)
    jobs = get_db().scalars(select(Job)).all()
    code, body = overall_health({j.slug: stored_status(j) for j in jobs})
    return _text(body, code)


@bp.get("/health/jobs/<job>")
def health_job(job: str):
    if not health_token_ok():
        return _text("missing or invalid health token", 401)
    row = get_db().scalar(select(Job).where(Job.slug == job))
    if row is None:
        return _text("unknown job", 404)
    status = stored_status(row)
    if status.state == DISABLED:
        return _text("disabled", 200)
    code, body = job_health(status)
    return _text(body, code)
