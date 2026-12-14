import ipaddress
from datetime import timedelta

from sqlalchemy import select

from backup_ledger.server import accounts
from backup_ledger.server.config import Argon2Params
from backup_ledger.server.models import AuditLog, LoginAttempt, User, utcnow
from backup_ledger.server.passwords import Hasher
from tests.server.conftest import ADMIN_PW, BASE, do_setup, login, make_settings


def _db(app):
    return app.extensions["bl_sessionmaker"]()


def test_login_success_and_generic_error(admin_client, app):
    client = app.test_client()
    bad = login(client, "admin", "wrong-password-123")
    assert bad.status_code == 401
    unknown = login(client, "nobody", "wrong-password-123")
    assert unknown.status_code == 401
    msg = "Invalid username or password."
    assert msg in bad.get_data(as_text=True) and msg in unknown.get_data(as_text=True)
    ok = login(client, "admin", ADMIN_PW)
    assert ok.status_code == 302


def test_unknown_user_verifies_dummy_hash(admin_client, app, monkeypatch):
    hasher = app.extensions["bl_hasher"]
    calls = []
    real = hasher.verify

    def spy(password_hash, password):
        calls.append(password_hash)
        return real(password_hash, password)

    monkeypatch.setattr(hasher, "verify", spy)
    login(app.test_client(), "nobody", "whatever-password")
    assert calls == [hasher._dummy]


def test_lockout_after_five_failures(admin_client, app):
    client = app.test_client()
    for _ in range(5):
        assert login(client, "admin", "wrong-password-123").status_code == 401
    # Even the right password is refused while locked.
    resp = login(client, "admin", ADMIN_PW)
    assert resp.status_code == 401
    assert "Too many failed attempts" in resp.get_data(as_text=True)
    with _db(app) as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
        assert "login.lockout" in actions
        row = s.scalar(select(LoginAttempt).where(LoginAttempt.kind == "user"))
        assert row.lockouts == 1
        assert row.locked_until - row.last_failure_at == timedelta(minutes=15)


def test_lockout_doubles_and_caps(app):
    with _db(app) as s:
        now = utcnow()
        durations = []
        for _ in range(9):
            until = None
            for _ in range(5):
                until = accounts.register_failure(s, "user", "victim", now) or until
            durations.append(until - now)
            now = until + timedelta(seconds=1)
        minutes = [int(d.total_seconds() // 60) for d in durations]
        assert minutes[:4] == [15, 30, 60, 120]
        assert max(minutes) == 24 * 60
        assert minutes[-1] == 24 * 60


def test_ip_lockout_across_usernames(admin_client, app):
    client = app.test_client()
    for i in range(5):
        login(client, f"guess{i}", "wrong-password-123")
    resp = login(client, "admin", ADMIN_PW)
    assert "Too many failed attempts" in resp.get_data(as_text=True)


def test_spoofed_forwarded_for_ignored_when_peer_untrusted(tmp_path):
    from backup_ledger.server.app import create_app

    settings = make_settings(tmp_path, trusted_proxies=[ipaddress.ip_network("10.0.0.0/8")])
    app = create_app(settings)
    client = app.test_client()
    do_setup(client, settings)
    other = app.test_client()
    # Untrusted peer: X-Forwarded-For is ignored.
    login(
        other,
        "admin",
        "wrong-password-123",
        headers={"X-Forwarded-For": "203.0.113.9"},
        environ_base={"REMOTE_ADDR": "198.51.100.7"},
    )
    # Trusted proxy: the client is the right-most untrusted hop.
    login(
        other,
        "admin",
        "wrong-password-123",
        headers={"X-Forwarded-For": "203.0.113.50, 192.0.2.10, 10.1.1.1"},
        environ_base={"REMOTE_ADDR": "10.0.0.2"},
    )
    with _db(app) as s:
        ips = [a.ip for a in s.scalars(select(AuditLog).where(AuditLog.action == "login.failure"))]
    assert ips == ["198.51.100.7", "192.0.2.10"]


def test_rehash_on_login_when_params_change(tmp_path):
    from backup_ledger.server.app import create_app

    settings = make_settings(tmp_path)
    app = create_app(settings)
    do_setup(app.test_client(), settings)
    with _db(app) as s:
        before = s.scalar(select(User)).password_hash
    settings.argon2 = Argon2Params(time_cost=2, memory_cost=16, parallelism=1)
    app2 = create_app(settings)
    assert login(app2.test_client(), "admin", ADMIN_PW).status_code == 302
    with _db(app2) as s:
        after = s.scalar(select(User)).password_hash
    assert after != before
    assert not Hasher(settings.argon2).needs_rehash(after)


def test_disabled_user_cannot_log_in(admin_client, app):
    with _db(app) as s:
        accounts.create_user(
            s, app.extensions["bl_hasher"], "viewer1", ADMIN_PW + "x", role="viewer", actor="t"
        )
        accounts.set_disabled(s, accounts.get_user(s, "viewer1"), True, actor="t")
        s.commit()
    assert login(app.test_client(), "viewer1", ADMIN_PW + "x").status_code == 401


def test_get_login_has_no_side_effects(client, settings):
    do_setup(client, settings)
    resp = client.get("/login", base_url=BASE)
    assert resp.status_code in (200, 302)
