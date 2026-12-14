from sqlalchemy import select

from backup_ledger.server import cli
from backup_ledger.server.db import make_engine, make_session_factory
from backup_ledger.server.models import User

PW = "cli-created-passphrase"


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("BL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BL_SERVER_CONFIG", "")


def _users(tmp_path):
    with make_session_factory(make_engine(f"sqlite:///{tmp_path}/backup-ledger.db"))() as s:
        return {u.username: u for u in s.scalars(select(User))}


def test_version(capsys):
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip()


def test_db_upgrade_and_check(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert cli.main(["db", "upgrade"]) == 0
    assert cli.main(["db", "check"]) == 0
    assert (tmp_path / "backup-ledger.db").exists()


def test_user_create_and_reset(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    answers = iter([PW, PW, PW + "-new", PW + "-new"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.main(["user", "create", "--admin", "Alice"]) == 0
    users = _users(tmp_path)
    assert users["alice"].role == "admin"
    old_hash = users["alice"].password_hash
    assert cli.main(["user", "reset-password", "alice"]) == 0
    assert _users(tmp_path)["alice"].password_hash != old_hash
    out = capsys.readouterr().out
    assert PW not in out


def test_user_create_rejects_weak_password(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "password")
    assert cli.main(["user", "create", "bob"]) == 1
    assert _users(tmp_path) == {}


def test_config_error_exit(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("BL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BL_SERVER_CONFIG", str(tmp_path / "missing.yml"))
    assert cli.main(["db", "upgrade"]) == 78


def test_alerts_test_cli(monkeypatch, tmp_path, capsys):
    from tests.server.stack import SECRETS, Capture, start_stub

    srv, url = start_stub()
    try:
        cfg = tmp_path / "server.yml"
        cfg.write_text(
            "alerts:\n"
            f"  - type: webhook\n    url: {url}/hook\n    secret_env: BL_WEBHOOK_SECRET\n"
            f"  - type: ntfy\n    url: {url}/topic-secret-name\n"
        )
        monkeypatch.setenv("BL_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("BL_SERVER_CONFIG", str(cfg))
        monkeypatch.setenv("BL_WEBHOOK_SECRET", SECRETS["BL_WEBHOOK_SECRET"])
        assert cli.main(["alerts", "test"]) == 0
        out = capsys.readouterr()
        assert "ok      webhook 127.0.0.1" in out.out and "ntfy 127.0.0.1" in out.out
        assert "topic-secret-name" not in out.out + out.err
        assert [p for p, _h, _b in Capture.log] == ["/hook", "/topic-secret-name"]
        Capture.code = 500
        assert cli.main(["alerts", "test"]) == 1
        assert "HTTP 500" in capsys.readouterr().err
    finally:
        srv.shutdown()


def test_alerts_test_cli_without_channels(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    assert cli.main(["alerts", "test"]) == 1
    assert "no alert channels" in capsys.readouterr().err


def test_serve_logs_version_line_before_listening(monkeypatch, tmp_path, caplog):
    import logging

    import waitress

    from backup_ledger.common.version import get_version

    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("BL_BUILD_REVISION", "abcdef0123456789")
    monkeypatch.setattr(waitress, "serve", lambda *a, **k: None)
    with caplog.at_level(logging.INFO):
        assert cli.main(["serve"]) == 0
    msgs = [r.getMessage() for r in caplog.records]
    starting = f"backup-ledger server {get_version()} (rev abcdef012345) starting"
    assert starting in msgs
    assert msgs.index(starting) < next(
        i for i, m in enumerate(msgs) if m.startswith("listening on")
    )


def test_version_flag_and_command_include_revision(monkeypatch, capsys):
    import pytest

    from backup_ledger.common.version import get_version

    monkeypatch.setenv("BL_BUILD_REVISION", "abcdef0123456789")
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == f"{get_version()} (rev abcdef012345)"
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == (
        f"backup-ledger-server {get_version()} (rev abcdef012345)"
    )
