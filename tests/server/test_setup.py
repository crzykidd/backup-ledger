import stat

from tests.server.conftest import ADMIN_PW, BASE, do_setup, post_form


def test_token_file_written_mode_600(settings, app):
    path = settings.setup_token_path
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(path.read_text().strip()) >= 43  # 256 bits, urlsafe base64


def test_setup_log_line_has_no_token(settings, caplog, tmp_path):
    import logging

    from backup_ledger.server.app import create_app

    caplog.set_level(logging.INFO)
    create_app(settings)
    token = settings.setup_token_path.read_text().strip()
    lines = [r.getMessage() for r in caplog.records if "first-run setup" in r.getMessage()]
    assert lines == [
        f"first-run setup: open {BASE}/setup and paste the token from {settings.setup_token_path}"
    ]
    assert all(token not in r.getMessage() for r in caplog.records)


def test_everything_redirects_to_setup_while_no_user(client):
    for path in ("/", "/login", "/users", "/jobs/new"):
        resp = client.get(path, base_url=BASE)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/setup")


def test_setup_requires_token(client, settings):
    resp = post_form(
        client,
        "/setup",
        {"setup_token": "", "username": "admin", "password": ADMIN_PW, "confirm": ADMIN_PW},
    )
    assert resp.status_code == 400
    assert settings.setup_token_path.exists()


def test_wrong_token_rejected(client, settings):
    resp = post_form(
        client,
        "/setup",
        {
            "setup_token": "nope" * 11,
            "username": "admin",
            "password": ADMIN_PW,
            "confirm": ADMIN_PW,
        },
    )
    assert resp.status_code == 400
    assert "setup token is wrong" in resp.get_data(as_text=True)


def test_setup_is_one_time(client, settings):
    resp = do_setup(client, settings)
    assert resp.status_code == 302
    assert not settings.setup_token_path.exists()
    assert client.get("/setup", base_url=BASE).status_code == 404
    # A second attempt (even with a session) is a 404 too.
    assert client.post("/setup", base_url=BASE, headers={"Origin": BASE}).status_code in (403, 404)


def test_setup_enforces_password_policy(client, settings):
    token = settings.setup_token_path.read_text().strip()
    resp = post_form(
        client,
        "/setup",
        {"setup_token": token, "username": "admin", "password": "short", "confirm": "short"},
    )
    assert resp.status_code == 400
    assert settings.setup_token_path.exists()


def test_env_bootstrap(tmp_path):
    from sqlalchemy import select

    from backup_ledger.server.app import create_app
    from backup_ledger.server.models import User
    from tests.server.conftest import make_settings

    pw_file = tmp_path / "pw"
    pw_file.write_text(ADMIN_PW + "\n")
    settings = make_settings(tmp_path, admin_user="root-admin", admin_password_file=pw_file)
    app = create_app(settings)
    assert not settings.setup_token_path.exists()
    with app.extensions["bl_sessionmaker"]() as s:
        users = s.scalars(select(User)).all()
    assert [(u.username, u.role) for u in users] == [("root-admin", "admin")]


def test_admin_password_in_env_refused():
    import pytest

    from backup_ledger.common.errors import ConfigError
    from backup_ledger.server.config import Settings

    with pytest.raises(ConfigError, match="BL_ADMIN_PASSWORD_FILE"):
        Settings.from_env({"BL_ADMIN_PASSWORD": "x", "BL_SERVER_CONFIG": ""})
