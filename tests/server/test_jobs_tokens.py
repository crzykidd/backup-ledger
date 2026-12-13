import json
import re

from sqlalchemy import select, text

from backup_ledger.server.models import AuditLog, Job, JobToken
from backup_ledger.server.tokens import token_hash
from tests.server.conftest import BASE, post_form
from tests.server.reportdata import report

_TOKEN_RE = re.compile(r"BL_REPORT_TOKEN=(blr_[A-Za-z0-9_-]+)")


def _db(app):
    return app.extensions["bl_sessionmaker"]()


def _new_job(client, slug="forgejo"):
    resp = post_form(client, "/jobs/new", {"slug": slug})
    assert resp.status_code == 201
    return _TOKEN_RE.search(resp.get_data(as_text=True)).group(1)


def _report(app, token, **changes):
    return app.test_client().post(
        "/api/v1/reports",
        data=json.dumps(report(**changes)),
        headers={"Authorization": f"Bearer {token}"},
        content_type="application/json",
    )


def test_new_job_shows_token_once_and_stores_hash(admin_client, app):
    token = _new_job(admin_client)
    with _db(app) as s:
        rows = s.scalars(select(JobToken)).all()
        assert [r.token_sha256 for r in rows] == [token_hash(token)]
        # The plaintext token appears nowhere in the database.
        dump = "\n".join(s.connection().connection.driver_connection.iterdump())
    assert token not in dump
    jobs_page = admin_client.get("/", base_url=BASE).get_data(as_text=True)
    assert token not in jobs_page
    assert "awaiting first report" in jobs_page
    assert _report(app, token).status_code == 201


def test_rotation_invalidates_old_token(admin_client, app):
    old = _new_job(admin_client)
    resp = post_form(admin_client, "/jobs/forgejo/rotate", {}, page="/")
    assert resp.status_code == 200
    new = _TOKEN_RE.search(resp.get_data(as_text=True)).group(1)
    assert new != old
    assert _report(app, old).status_code == 401
    assert _report(app, new).status_code == 201


def test_invalid_slug_rejected(admin_client):
    resp = post_form(admin_client, "/jobs/new", {"slug": "Bad Name"})
    assert resp.status_code == 400
    _new_job(admin_client, "dup")
    assert post_form(admin_client, "/jobs/new", {"slug": "dup"}).status_code == 400


def test_disable_enable_and_delete(admin_client, app):
    token = _new_job(admin_client)
    assert _report(app, token).status_code == 201
    post_form(admin_client, "/jobs/forgejo/enabled", {"enabled": "0"}, page="/")
    with _db(app) as s:
        assert s.scalar(select(Job)).enabled is False
    post_form(admin_client, "/jobs/forgejo/enabled", {"enabled": "1"}, page="/")
    # Delete needs the typed confirmation.
    resp = post_form(admin_client, "/jobs/forgejo/delete", {"confirm_slug": "nope"})
    assert resp.status_code == 400
    resp = post_form(admin_client, "/jobs/forgejo/delete", {"confirm_slug": "forgejo"})
    assert resp.status_code == 302
    with _db(app) as s:
        for table in ("jobs", "runs", "run_uploads", "run_sources", "job_tokens", "job_tiers"):
            assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 0, table  # noqa: S608
        actions = [a.action for a in s.scalars(select(AuditLog))]
    for action in (
        "job.created",
        "token.minted",
        "token.rotated",
        "job.disabled",
        "job.enabled",
        "job.deleted",
    ):
        if action == "token.rotated":
            continue
        assert action in actions
    assert _report(app, token).status_code == 401


def test_cli_token_new_and_revoke(tmp_path, monkeypatch, capsys):
    from backup_ledger.server import cli

    monkeypatch.setenv("BL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BL_SERVER_CONFIG", "")
    assert cli.main(["token", "new", "--job", "forgejo"]) == 0
    out = capsys.readouterr().out
    token = _TOKEN_RE.search(out).group(1)
    # A second mint needs --rotate.
    assert cli.main(["token", "new", "--job", "forgejo"]) == 1
    assert cli.main(["token", "new", "--job", "forgejo", "--rotate"]) == 0
    token2 = _TOKEN_RE.search(capsys.readouterr().out).group(1)
    assert token2 != token
    assert cli.main(["token", "revoke", "--job", "forgejo"]) == 0
    from backup_ledger.server.db import make_engine, make_session_factory

    with make_session_factory(make_engine(f"sqlite:///{tmp_path}/backup-ledger.db"))() as s:
        rows = s.scalars(select(JobToken)).all()
    assert len(rows) == 2 and all(r.revoked_at is not None for r in rows)
    assert {r.token_sha256 for r in rows} == {token_hash(token), token_hash(token2)}
