from sqlalchemy import select

from backup_ledger.server import accounts
from backup_ledger.server.models import User
from tests.server.conftest import ADMIN_PW, BASE, login, post_form

VIEWER_PW = "viewer-passphrase-long"


def _db(app):
    return app.extensions["bl_sessionmaker"]()


def _viewer(app):
    with _db(app) as s:
        accounts.create_user(
            s, app.extensions["bl_hasher"], "viewer1", VIEWER_PW, role="viewer", actor="t"
        )
        s.commit()
    c = app.test_client()
    assert login(c, "viewer1", VIEWER_PW).status_code == 302
    return c


def test_viewer_cannot_reach_admin_routes(admin_client, app):
    post_form(admin_client, "/jobs/new", {"slug": "job1"})
    viewer = _viewer(app)
    assert viewer.get("/", base_url=BASE).status_code == 200
    for path in ("/users", "/users/new", "/jobs/new", "/jobs/job1/delete"):
        assert viewer.get(path, base_url=BASE).status_code == 403, path
    resp = post_form(viewer, "/jobs/job1/rotate", {}, page="/")
    assert resp.status_code == 403
    resp = post_form(viewer, "/users/admin/delete", {}, page="/")
    assert resp.status_code == 403


def test_last_admin_protected(admin_client, app):
    for action, data in (("delete", {}), ("disable", {}), ("role", {"role": "viewer"})):
        resp = post_form(admin_client, f"/users/admin/{action}", data, page="/users")
        assert resp.status_code == 400, action
        assert "last active admin" in resp.get_data(as_text=True)
    with _db(app) as s:
        admin = s.scalar(select(User).where(User.username == "admin"))
        assert admin.role == "admin" and not admin.disabled


def test_second_admin_allows_demotion(admin_client, app):
    with _db(app) as s:
        accounts.create_user(
            s, app.extensions["bl_hasher"], "admin2", ADMIN_PW + "2", role="admin", actor="t"
        )
        s.commit()
    resp = post_form(admin_client, "/users/admin2/role", {"role": "viewer"}, page="/users")
    assert resp.status_code == 302
    with _db(app) as s:
        assert accounts.get_user(s, "admin2").role == "viewer"


def test_new_user_must_change_password(admin_client, app):
    resp = post_form(
        admin_client,
        "/users/new",
        {"username": "newbie", "role": "viewer", "password": VIEWER_PW, "confirm": VIEWER_PW},
    )
    assert resp.status_code == 302
    c = app.test_client()
    login(c, "newbie", VIEWER_PW)
    resp = c.get("/", base_url=BASE)
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/account/password")


def test_force_password_change(admin_client, app):
    viewer = _viewer(app)
    post_form(admin_client, "/users/viewer1/force-password-change", {}, page="/users")
    # Sessions revoked; on next login the user must change the password.
    assert viewer.get("/", base_url=BASE).status_code == 302
    login(viewer, "viewer1", VIEWER_PW)
    assert viewer.get("/", base_url=BASE).headers["Location"].endswith("/account/password")
