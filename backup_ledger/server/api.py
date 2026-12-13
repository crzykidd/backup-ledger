"""Report API (design §5). Bearer-token auth only: no session, no CSRF."""

from __future__ import annotations

import json
import logging
from typing import Any

from flask import Blueprint, current_app, jsonify, request
from pydantic import ValidationError
from werkzeug.exceptions import RequestEntityTooLarge

from backup_ledger.common.report_schema import API_REVISION_MAX, API_REVISION_MIN, Report
from backup_ledger.common.version import get_version
from backup_ledger.server import hooks, reports, tokens
from backup_ledger.server.app import get_db
from backup_ledger.server.models import utcnow

log = logging.getLogger(__name__)
bp = Blueprint("api", __name__, url_prefix="/api/v1")


def _accepts() -> dict[str, int]:
    return {"min": API_REVISION_MIN, "max": API_REVISION_MAX}


def _error(status: int, message: str, **extra: Any):
    return jsonify({"error": message, **extra}), status


def bearer_token() -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


@bp.get("/meta")
def meta():
    return jsonify(
        {"version": get_version(), "api_revision": API_REVISION_MAX, "accepts": _accepts()}
    )


@bp.post("/reports")
def post_report():
    db = get_db()
    presented = bearer_token()
    token = tokens.lookup(db, presented) if presented else None
    if token is None:
        resp = jsonify({"error": "missing or invalid report token"})
        resp.headers["WWW-Authenticate"] = "Bearer"
        return resp, 401
    try:
        body = request.get_data(cache=False)
    except RequestEntityTooLarge:
        return _error(413, "report too large")
    try:
        raw = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _error(400, "body is not valid JSON")
    if not isinstance(raw, dict):
        return _error(400, "body must be a JSON object")
    revision = raw.get("api_revision")
    if (
        not isinstance(revision, int)
        or isinstance(revision, bool)
        or not API_REVISION_MIN <= revision <= API_REVISION_MAX
    ):
        return _error(
            426,
            f"server accepts api_revision {API_REVISION_MIN}-{API_REVISION_MAX}",
            accepts=_accepts(),
        )
    try:
        report = Report.model_validate(raw)
    except ValidationError as exc:
        problems = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:20]]
        return _error(400, "invalid report", problems=problems)
    job = token.job
    if report.job != job.slug:
        return _error(403, "this token is not valid for that job")
    token.last_used_at = utcnow()
    result = reports.ingest(db, job, report)
    db.commit()
    if result.changed and result.run is not None and report.is_final:
        try:
            hooks.on_report(job.id, result.run.id)
        except Exception:  # noqa: BLE001 - a hook failure must not fail the report
            log.exception("on_report hook failed for job %s", job.slug)
    body_out: dict[str, Any] = {"job": job.slug, "run_id": report.run_id, "result": result.message}
    if result.http_status == 409 and result.run is not None:
        body_out["status"] = result.run.status
    current_app.logger.debug("report %s/%s -> %s", job.slug, report.run_id, result.http_status)
    return jsonify(body_out), result.http_status
