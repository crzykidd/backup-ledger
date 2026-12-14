from datetime import timedelta

from sqlalchemy import select

from backup_ledger.server import accounts
from backup_ledger.server.models import UserSession
from backup_ledger.server.ui import SESSION_COOKIE
from tests.server.conftest import ADMIN_PW, BASE, do_setup, login, make_settings, post_form


def _db(app):
    return app.extensions["bl_sessionmaker"]()


def _session_cookie(resp):
    return [h for h in resp.headers.getlist("Set-Cookie") if h.startswith(SESSION_COOKIE + "=")]


def test_cookie_attributes(client, settings):
    resp = do_setup(client, settings)
    (cookie,) = _session_cookie(resp)
    parts = [p.strip().lower() for p in cookie.split(";")]
    assert "secure" in parts
    assert "httponly" in parts
    assert "samesite=strict" in parts
    assert "path=/" in parts
    assert not any(p.startswith("domain=") for p in parts)


def test_only_session_hash_stored(client, settings, app):
    resp = do_setup(client, settings)
    (cookie,) = _session_cookie(resp)
    value = cookie.split(";")[0].split("=", 1)[1]
    with _db(app) as s:
        rows = s.scalars(select(UserSession)).all()
    assert len(rows) == 1
    assert rows[0].id_sha256 != value and len(rows[0].id_sha256) == 64


def test_insecure_cookies_flag(tmp_path, caplog):
    from backup_ledger.server.app import create_app

    settings = make_settings(tmp_path, insecure_cookies=True)
    app = create_app(settings)
    resp = do_setup(app.test_client(), settings)
    cookie = [h for h in resp.headers.getlist("Set-Cookie") if h.startswith("bl_session=")][0]
    assert "secure" not in cookie.lower()
    assert any("BL_INSECURE_COOKIES" in r.getMessage() for r in caplog.records)


def test_idle_and_absolute_expiry(admin_client, app):
    with _db(app) as s:
        user = accounts.get_user(s, "admin")
        new = accounts.create_session(s, user, None)
        s.commit()
        row = new.session
        now = row.created_at
        assert accounts.load_session(s, new.cookie_value, now + timedelta(hours=11)) is not None
        s.commit()
        assert (
            accounts.load_session(s, new.cookie_value, now + timedelta(hours=11 + 12, minutes=30))
            is None
        )

        new2 = accounts.create_session(s, user, None)
        s.commit()
        t = new2.session.created_at
        # Keep it active (touched every few hours) past the absolute limit.
        for h in range(4, 7 * 24, 4):
            assert accounts.load_session(s, new2.cookie_value, t + timedelta(hours=h)) is not None
        assert accounts.load_session(s, new2.cookie_value, t + timedelta(days=7, minutes=1)) is None


def test_rotation_on_login(admin_client, app):
    # admin_client already has a session from setup; logging in again replaces it.
    with _db(app) as s:
        before = {r.id_sha256 for r in s.scalars(select(UserSession))}
    resp = login(admin_client, "admin", ADMIN_PW, page="/")
    assert resp.status_code == 302
    with _db(app) as s:
        after = {r.id_sha256 for r in s.scalars(select(UserSession))}
    assert len(after) == 1 and after.isdisjoint(before)


def test_password_change_revokes_other_sessions(admin_client, app):
    other = app.test_client()
    assert login(other, "admin", ADMIN_PW).status_code == 302
    assert other.get("/", base_url=BASE).status_code == 200
    new_pw = "another-long-passphrase-42"
    resp = post_form(
        admin_client,
        "/account/password",
        {"current": ADMIN_PW, "password": new_pw, "confirm": new_pw},
    )
    assert resp.status_code == 302
    # The other browser is logged out; this one got a fresh session.
    assert other.get("/", base_url=BASE).status_code == 302
    assert admin_client.get("/", base_url=BASE).status_code == 200


def test_logout_revokes(admin_client, app):
    resp = post_form(admin_client, "/logout", {}, page="/")
    assert resp.status_code == 302
    with _db(app) as s:
        assert s.scalars(select(UserSession)).all() == []
    assert admin_client.get("/", base_url=BASE).status_code == 302


def test_admin_revokes_all_sessions_of_user(admin_client, app):
    with _db(app) as s:
        accounts.create_user(
            s, app.extensions["bl_hasher"], "viewer1", ADMIN_PW + "v", role="viewer", actor="t"
        )
        s.commit()
    viewer = app.test_client()
    login(viewer, "viewer1", ADMIN_PW + "v")
    resp = post_form(admin_client, "/users/viewer1/revoke-sessions", {}, page="/users")
    assert resp.status_code == 302
    assert viewer.get("/", base_url=BASE).status_code == 302
