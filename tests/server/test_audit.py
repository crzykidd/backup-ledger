"""Audit entries never contain passwords, session IDs or tokens."""

import re

from sqlalchemy import select

from backup_ledger.server.models import AuditLog
from tests.server.conftest import ADMIN_PW, BASE, login, post_form

PW2 = "second-long-passphrase-9"


def test_audit_has_no_secrets(client, settings, app):
    setup_token = settings.setup_token_path.read_text().strip()
    from tests.server.conftest import do_setup

    resp = do_setup(client, settings)
    session_cookies = [h.split(";")[0].split("=", 1)[1] for h in resp.headers.getlist("Set-Cookie")]
    session_cookies = [c for c in session_cookies if c]
    resp = post_form(client, "/jobs/new", {"slug": "forgejo"})
    token = re.search(r"BL_REPORT_TOKEN=(\S+?)<", resp.get_data(as_text=True)).group(1)
    resp = post_form(client, "/jobs/forgejo/rotate", {}, page="/")
    token2 = re.search(r"BL_REPORT_TOKEN=(\S+?)<", resp.get_data(as_text=True)).group(1)
    post_form(
        client, "/users/new", {"username": "v1", "role": "viewer", "password": PW2, "confirm": PW2}
    )
    login(app.test_client(), "admin", "a-wrong-password-here")
    post_form(
        client,
        "/account/password",
        {"current": ADMIN_PW, "password": PW2 + "x", "confirm": PW2 + "x"},
    )
    with app.extensions["bl_sessionmaker"]() as s:
        rows = s.scalars(select(AuditLog)).all()
    blob = "\n".join(f"{r.actor} {r.ip} {r.action} {r.target} {r.detail}" for r in rows)
    actions = {r.action for r in rows}
    assert {
        "setup.admin_created",
        "job.created",
        "token.minted",
        "token.rotated",
        "user.created",
        "login.failure",
        "user.password_changed",
    } <= actions
    for secret in [
        ADMIN_PW,
        PW2,
        PW2 + "x",
        "a-wrong-password-here",
        setup_token,
        token,
        token2,
        *session_cookies,
    ]:
        assert secret not in blob
    assert client.get("/", base_url=BASE).status_code == 200
