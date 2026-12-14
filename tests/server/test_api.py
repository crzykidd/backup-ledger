import json

from sqlalchemy import select

from backup_ledger.server import hooks, tokens
from backup_ledger.server.models import Job, Run, RunSource, RunUpload
from tests.server.reportdata import report, unchanged_report


def _db(app):
    return app.extensions["bl_sessionmaker"]()


def _mint(app, slug="forgejo"):
    with _db(app) as s:
        job = tokens.create_job(s, slug, actor="test")
        token = tokens.mint(s, job, actor="test")
        s.commit()
    return token


def _post(client, token, payload, **kw):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    headers.update(kw.pop("headers", {}))
    data = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    return client.post(
        "/api/v1/reports", data=data, headers=headers, content_type="application/json", **kw
    )


def test_meta_and_revision_header(client):
    resp = client.get("/api/v1/meta")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["api_revision"] == 1 and body["accepts"] == {"min": 1, "max": 1}
    assert resp.headers["X-Backup-Ledger-API-Revision"] == "1"
    assert client.get("/healthz").headers["X-Backup-Ledger-API-Revision"] == "1"


def test_auth_required(client, app):
    _mint(app)
    assert _post(client, None, report()).status_code == 401
    assert _post(client, "blr_wrong", report()).status_code == 401
    resp = client.post("/api/v1/reports", data="{}", headers={"Authorization": "Basic abc"})
    assert resp.status_code == 401


def test_job_binding(client, app):
    token = _mint(app, "forgejo")
    _mint(app, "other")
    assert _post(client, token, report(job="other")).status_code == 403


def test_created_updated_conflict(client, app):
    token = _mint(app)
    calls = []
    orig = hooks.on_report
    hooks.on_report = lambda job_id, run_pk: calls.append((job_id, run_pk))
    try:
        assert (
            _post(client, token, report(status="running", ended_at=None, bundle=None)).status_code
            == 201
        )
        assert calls == []  # hook only for final reports
        assert _post(client, token, report()).status_code == 200  # running -> uploaded
        assert len(calls) == 1
        assert _post(client, token, report()).status_code == 200  # retried final: no-op
        assert len(calls) == 1
        resp = _post(client, token, report(status="failed", error="x"))
        assert resp.status_code == 409
    finally:
        hooks.on_report = orig
    with _db(app) as s:
        run = s.scalar(select(Run))
        assert run.status == "uploaded" and run.bytes == 301223344
        assert len(s.scalars(select(RunUpload)).all()) == 2
        assert len(s.scalars(select(RunSource)).all()) == 2
        job = s.scalar(select(Job))
        assert job.first_seen_at is not None and job.schedule == "30 3 * * *"
        assert job.last_upload_run_pk == run.id and job.last_change_run_pk == run.id
        assert job.max_upload_age_s == 86400
        assert sorted((t.tier, t.bucket, t.is_finest) for t in job.tiers) == [
            ("daily", "backups-example-daily", True),
            ("weekly", "backups-example-weekly", False),
        ]


def test_unchanged_run_links_reference(client, app):
    token = _mint(app)
    first = report()
    assert _post(client, token, first).status_code == 201
    assert _post(client, token, unchanged_report(first["run_id"])).status_code == 201
    with _db(app) as s:
        runs = s.scalars(select(Run).order_by(Run.id)).all()
        assert runs[1].unchanged_since_run_pk == runs[0].id
        refs = s.scalars(select(RunUpload).where(RunUpload.run_pk == runs[1].id)).all()
        assert [r.is_reference for r in refs] == [True]
        assert s.scalars(select(RunSource).where(RunSource.run_pk == runs[1].id)).all() == []


def test_revision_out_of_range(client, app):
    token = _mint(app)
    resp = _post(client, token, report(api_revision=99))
    assert resp.status_code == 426
    assert resp.get_json()["accepts"] == {"min": 1, "max": 1}


def test_size_limit(client, app):
    token = _mint(app)
    big = report(error="x" * (300 * 1024))
    assert _post(client, token, big).status_code == 413


def test_invalid_json_and_schema(client, app):
    token = _mint(app)
    assert _post(client, token, b"not json").status_code == 400
    assert _post(client, token, report(status="bogus")).status_code == 400


def test_error_is_redacted_on_receipt(client, app):
    token = _mint(app)
    payload = report(
        status="failed", bundle=None, error="connect postgres://u:hunter2secret@db failed"
    )
    assert _post(client, token, payload).status_code == 201
    with _db(app) as s:
        err = s.scalar(select(Run)).error
    assert "hunter2secret" not in err and "[REDACTED]" in err


def test_api_needs_no_session_or_csrf(app):
    """No cookies, no CSRF token, cross-origin header: the bearer token is enough."""
    token = _mint(app)
    client = app.test_client(use_cookies=False)
    resp = _post(client, token, report(), headers={"Origin": "https://evil.example.net"})
    assert resp.status_code == 201


def test_api_works_before_setup(client, app):
    """The report API doesn't redirect to /setup."""
    token = _mint(app)
    assert _post(client, token, report()).status_code == 201


def test_healthz_and_empty_health(app, settings):
    client = app.test_client()
    assert client.get("/healthz").status_code == 200
    assert client.get("/health").status_code == 200  # no jobs, nothing failing
    assert client.get("/health/jobs/forgejo").status_code == 404


def test_health_token(tmp_path):
    from backup_ledger.server.app import create_app
    from tests.server.conftest import make_settings

    app = create_app(make_settings(tmp_path, environ={"BL_HEALTH_TOKEN": "health-secret-value"}))
    client = app.test_client()
    assert client.get("/health").status_code == 401
    assert client.get("/health?token=wrong").status_code == 401
    assert client.get("/health?token=health-secret-value").status_code == 200
    resp = client.get("/health/jobs/x", headers={"Authorization": "Bearer health-secret-value"})
    assert resp.status_code == 404  # authorised, but there is no such job
    assert client.get("/healthz").status_code == 200  # liveness stays open
