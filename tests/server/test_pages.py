"""The status pages: content, roles, and that no secret is ever rendered."""

from __future__ import annotations

import re

import pytest
from sqlalchemy import select

pytest.importorskip("moto")
from moto import mock_aws  # noqa: E402

from backup_ledger.server import accounts  # noqa: E402
from backup_ledger.server.models import AlertEvent, AuditLog, Run  # noqa: E402
from tests.server.conftest import ADMIN_PW, BASE, do_setup, login, post_form  # noqa: E402
from tests.server.stack import NTFY_TOPIC, SECRETS, Capture, Stack, start_stub  # noqa: E402

VIEWER_PW = "viewer-passphrase-long"


@pytest.fixture
def stack(tmp_path):
    srv, url = start_stub()
    with mock_aws():
        yield Stack(tmp_path, url, with_ntfy=True, health_token=True)
    srv.shutdown()


def _viewer(stack):
    with stack.db() as s:
        accounts.create_user(
            s, stack.app.extensions["bl_hasher"], "viewer1", VIEWER_PW, role="viewer", actor="t"
        )
        s.commit()
    client = stack.app.test_client()
    assert login(client, "viewer1", VIEWER_PW).status_code == 302
    return client


def _populate(stack):
    """Two jobs: one healthy with an unchanged streak and a tamper finding, one failed."""
    k1, k2 = stack.key(), stack.key()
    stack.put(k1, 100)
    stack.put(k2, 120)
    stack.post(stack.uploaded(k1, 100, run_id="r1"))
    stack.post(stack.uploaded(k2, 120, run_id="r2", content_hash="sha256:" + "cd" * 32))
    for _ in range(3):
        stack.post(stack.unchanged("r2", k2, 120, content_hash="sha256:" + "cd" * 32))
    stack.hide(k1)
    stack.post(
        {
            **stack.uploaded("x", 1, run_id="rf", status="failed", bundle=None, error="disk full"),
            "job": "wiki",
        },
        slug="wiki",
    )
    for slug in ("forgejo", "wiki"):
        stack.worker.verify(stack.job_id(slug))


def _urls(stack):
    with stack.db() as s:
        run_ids = [r.id for r in s.scalars(select(Run))]
    return [
        "/",
        "/jobs/forgejo",
        "/jobs/forgejo?page=2",
        "/jobs/wiki",
        *[f"/runs/{pk}" for pk in run_ids],
        "/buckets",
        "/alerts",
        "/users",
        "/jobs/new",
        "/account/password",
    ]


def test_jobs_page_orders_failing_first_and_shows_columns(stack):
    _populate(stack)
    stack.token("aaa-idle")
    do_setup(stack.client, stack.settings)
    html = stack.client.get("/", base_url=BASE).get_data(as_text=True)
    rows = re.findall(r'<a href="/jobs/([a-z-]+)">', html)
    # tamper (forgejo: a hide marker on r1's object) outranks failed (wiki); a job still
    # awaiting its first report sorts last even though its name sorts first.
    assert rows == ["forgejo", "wiki", "aaa-idle"]
    assert "last run failed: disk full" in html
    for column in ("Last run", "Last change", "Last upload", "Verified", "Next due", "Size"):
        assert column in html


def test_job_detail_collapses_unchanged_runs(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    html = stack.client.get("/jobs/forgejo", base_url=BASE).get_data(as_text=True)
    assert "unchanged ×3, from" in html
    assert "tamper: hide marker" in html
    assert "Acknowledge hide markers" in html
    assert "/health/jobs/forgejo" in html
    assert "daily" in html and SECRETS["BL_HEALTH_TOKEN"] not in html
    assert "db" in html and "postgres" in html  # latest upload's sources
    assert "Verification history" in html


def test_run_detail_for_unchanged_links_to_the_reference(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    with stack.db() as s:
        unchanged = s.scalar(select(Run).where(Run.status == "unchanged"))
        ref = s.scalar(select(Run).where(Run.run_id == "r2"))
        pk, ref_pk = unchanged.id, ref.id
    html = stack.client.get(f"/runs/{pk}", base_url=BASE).get_data(as_text=True)
    assert f'href="/runs/{ref_pk}"' in html and "Unchanged since" in html
    assert "forgejo/daily/" in html


def test_history_pages(stack):
    key = stack.key()
    stack.put(key, 1)
    for i in range(55):
        stack.post(stack.uploaded(key, 1, run_id=f"u{i:03d}", content_hash=f"sha256:{i:064d}"))
    do_setup(stack.client, stack.settings)
    first = stack.client.get("/jobs/forgejo", base_url=BASE).get_data(as_text=True)
    assert "page=2" in first and "Newer" not in first
    second = stack.client.get("/jobs/forgejo?page=2", base_url=BASE).get_data(as_text=True)
    assert "Newer" in second and "Older" not in second


def test_buckets_page_shows_last_four_of_the_key_id_only(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    html = stack.client.get("/buckets", base_url=BASE).get_data(as_text=True)
    assert "backups-example-daily" in html and "https://s3.example.com" in html
    assert "…1234" in html and "…5678" in html
    assert SECRETS["BL_LIST_DAILY_KEY_ID"] not in html


def test_alerts_page_and_test_button(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    page = stack.client.get("/alerts", base_url=BASE).get_data(as_text=True)
    assert "webhook 127.0.0.1" in page and "ntfy 127.0.0.1" in page
    assert NTFY_TOPIC not in page and "Send test alert" in page
    before = len(Capture.log)
    resp = post_form(stack.client, "/alerts/test", {}, page="/alerts")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("sent=ok")
    assert len(Capture.log) == before + 2  # webhook and ntfy
    hook = [e for e in Capture.log[before:] if e[0] == "/hook"][0]
    assert b'"event": "test"' in hook[2]
    with stack.db() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.action == "alerts.test"))
        tests = s.scalars(select(AlertEvent).where(AlertEvent.kind == "test")).all()
        assert len(tests) == 2 and all(e.job_id is None for e in tests)
    assert "Test alert sent" in stack.client.get("/alerts?sent=ok", base_url=BASE).get_data(
        as_text=True
    )


def test_viewer_sees_pages_but_no_admin_actions(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    viewer = _viewer(stack)
    for path in ("/", "/jobs/forgejo", "/buckets", "/alerts"):
        html = viewer.get(path, base_url=BASE)
        assert html.status_code == 200, path
        text = html.get_data(as_text=True)
        for admin_only in (
            "Rotate token",
            "Revoke token",
            "Acknowledge hide markers",
            "Send test alert",
            "New job",
            "Delete",
        ):
            assert admin_only not in text, (path, admin_only)
    assert viewer.get("/runs/1", base_url=BASE).status_code == 200
    assert (
        post_form(viewer, "/jobs/forgejo/acknowledge", {}, page="/jobs/forgejo").status_code == 403
    )
    assert post_form(viewer, "/alerts/test", {}, page="/alerts").status_code == 403
    assert stack.client.get("/jobs/missing", base_url=BASE).status_code == 404
    assert stack.client.get("/runs/99999", base_url=BASE).status_code == 404


def test_pages_require_login(stack):
    _populate(stack)
    do_setup(stack.client, stack.settings)
    anon = stack.app.test_client()
    for path in ("/", "/jobs/forgejo", "/runs/1", "/buckets", "/alerts"):
        resp = anon.get(path, base_url=BASE)
        assert resp.status_code == 302 and "/login" in resp.headers["Location"], path
    assert anon.get("/health", base_url=BASE).status_code == 401  # needs its own token


def test_no_secret_is_rendered_on_any_page(stack):
    """Secrets in env, in channel URLs and in minted tokens never reach a page."""
    _populate(stack)
    do_setup(stack.client, stack.settings)
    minted = post_form(stack.client, "/jobs/new", {"slug": "extra"})
    token_html = minted.get_data(as_text=True)
    plaintext_token = re.search(r"blr_[A-Za-z0-9_-]+", token_html).group(0)
    post_form(stack.client, "/alerts/test", {}, page="/alerts")
    viewer = _viewer(stack)
    secrets = [*SECRETS.values(), NTFY_TOPIC, plaintext_token, ADMIN_PW, VIEWER_PW]
    for client in (stack.client, viewer):
        for path in _urls(stack):
            resp = client.get(path, base_url=BASE)
            if client is viewer and path in ("/users", "/jobs/new"):
                assert resp.status_code == 403
                continue
            assert resp.status_code in (200, 302), path
            text = resp.get_data(as_text=True)
            for secret in secrets:
                assert secret not in text, (path, secret[:12])
    # The health token is a shared secret too: not in any health body either.
    for path in ("/health", "/health/jobs/forgejo"):
        resp = stack.client.get(path + "?token=" + SECRETS["BL_HEALTH_TOKEN"])
        assert SECRETS["BL_HEALTH_TOKEN"] not in resp.get_data(as_text=True)
    # Secrets are not in the database either.
    with stack.db() as s:
        dump = " ".join(
            str(row)
            for table in stack.app.extensions["bl_engine"].dialect.get_table_names(s.connection())
            for row in s.connection().exec_driver_sql(f"SELECT * FROM {table}")  # noqa: S608
        )
    for secret in [*SECRETS.values(), NTFY_TOPIC, plaintext_token]:
        assert secret not in dump
