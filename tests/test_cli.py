import os
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from backup_ledger.agent import health, keycheck, outbox, service
from backup_ledger.agent import run as run_mod
from backup_ledger.agent.cli import (
    EXIT_CONFIG,
    EXIT_FAILED,
    EXIT_KEYCHECK_WARNINGS,
    EXIT_LOCKED,
    EXIT_OK,
    main,
)
from backup_ledger.common.version import get_version, version_string

from .conftest import EXAMPLES, RECIPES

EXAMPLE = str(EXAMPLES / "forgejo-postgres" / "backup" / "agent.yml")


def run(args, capsys, monkeypatch, env=None):
    monkeypatch.setenv("BL_RECIPES_DIR", str(RECIPES))
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    code = main(args)
    return code, capsys.readouterr()


def test_validate_ok(capsys, monkeypatch):
    code, out = run(["config", "validate", "--config", EXAMPLE], capsys, monkeypatch)
    assert code == EXIT_OK
    assert "config ok" in out.out


def test_validate_prints_every_error_and_exits_2(tmp_path, capsys, monkeypatch, cfg):
    cfg["job"] = "BAD JOB"
    cfg["sources"][0]["password_env"] = "hunter2"
    path = tmp_path / "agent.yml"
    path.write_text(yaml.safe_dump(cfg))
    code, out = run(["config", "validate", "--config", str(path)], capsys, monkeypatch)
    assert code == EXIT_CONFIG
    assert "job:" in out.err and "sources.db.password_env:" in out.err
    assert out.out == ""


def test_validate_uses_bl_config(tmp_path, capsys, monkeypatch):
    code, out = run(["config", "validate"], capsys, monkeypatch, env={"BL_CONFIG": EXAMPLE})
    assert code == EXIT_OK


def test_validate_missing_file(capsys, monkeypatch):
    code, out = run(["config", "validate", "--config", "/nope/agent.yml"], capsys, monkeypatch)
    assert code == EXIT_CONFIG
    assert "not found" in out.err


def test_show_prints_expanded_yaml_with_env_names_only(capsys, monkeypatch):
    env = {"PG_BACKUP_PASSWORD": "super-secret-value", "BL_DAILY_KEY": "key-secret-value"}
    code, out = run(["config", "show", "--config", EXAMPLE], capsys, monkeypatch, env=env)
    assert code == EXIT_OK
    shown = yaml.safe_load(out.out)
    assert [s["name"] for s in shown["sources"]] == ["db", "data"]
    assert shown["sources"][0]["password_env"] == "PG_BACKUP_PASSWORD"
    assert "super-secret-value" not in out.out + out.err
    assert "key-secret-value" not in out.out + out.err


def test_show_refuses_an_age_identity_in_env(capsys, monkeypatch):
    secret = "AGE-SECRET" + "-KEY-" + "Q" * 40
    code, out = run(["config", "show", "--config", EXAMPLE], capsys, monkeypatch, env={"X": secret})
    assert code == EXIT_CONFIG
    assert secret not in out.out + out.err
    assert "X" in out.err


def _result(status="uploaded", exit_code=0, error=None):
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    return run_mod.RunResult(
        "rid",
        status,
        t0,
        t0 + timedelta(seconds=7),
        error,
        "h",
        [{"tier": "daily", "bucket": "b", "object_key": "k", "etag": "e", "bytes": 5}],
        exit_code,
        bundle_bytes=5,
    )


def test_run_once_summary_and_exit_codes(capsys, monkeypatch, tmp_path):
    seen = {}

    def fake_run_once(config, environ, *, state_dir, on_start, **kw):
        seen["state_dir"] = state_dir
        seen["on_start"] = on_start
        return _result()

    monkeypatch.setattr(run_mod, "run_once", fake_run_once)
    monkeypatch.setattr(outbox.OutboxSender, "process_once", lambda self: 0)
    env = {"BL_STATE_DIR": str(tmp_path / "st"), "BL_CONFIG": EXAMPLE}
    code, out = run(["run", "--once"], capsys, monkeypatch, env=env)
    assert code == EXIT_OK
    assert seen["state_dir"] == tmp_path / "st" and callable(seen["on_start"])
    assert out.out.strip() == "uploaded: tiers=daily bytes=5 duration=7s"

    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: _result("failed", 1, "boom"))
    code, out = run(["run", "--once"], capsys, monkeypatch, env=env)
    assert code == EXIT_FAILED and "failed" in out.out and "boom" in out.out

    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: _result("unchanged"))
    code, _ = run(["run", "--once"], capsys, monkeypatch, env=env)
    assert code == EXIT_OK


def test_run_once_locked_exits_75(capsys, monkeypatch, tmp_path):
    def locked(*a, **k):
        raise run_mod.RunLocked("x")

    monkeypatch.setattr(run_mod, "run_once", locked)
    env = {"BL_CONFIG": EXAMPLE, "BL_STATE_DIR": str(tmp_path)}
    code, out = run(["run", "--once"], capsys, monkeypatch, env=env)
    assert code == EXIT_LOCKED
    assert "another run is in progress" in out.err


def test_run_once_flush_failure_never_fails_the_command(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: _result())

    def boom(self):
        raise RuntimeError("down")

    monkeypatch.setattr(outbox.OutboxSender, "process_once", boom)
    env = {"BL_CONFIG": EXAMPLE, "BL_STATE_DIR": str(tmp_path)}
    code, out = run(["run", "--once"], capsys, monkeypatch, env=env)
    assert code == EXIT_OK


def test_run_once_bad_config_exits_2(capsys, monkeypatch):
    code, _ = run(["run", "--once", "--config", "/nope.yml"], capsys, monkeypatch)
    assert code == EXIT_CONFIG


def test_keycheck_clean_and_warnings(capsys, monkeypatch):
    env = {"BL_CONFIG": EXAMPLE}
    monkeypatch.setattr(keycheck, "check_keys", lambda c, e: [])
    code, out = run(["keycheck"], capsys, monkeypatch, env=env)
    assert code == EXIT_OK
    assert "all write keys are write-only (" in out.out and "calls denied)" in out.out

    monkeypatch.setattr(
        keycheck, "check_keys", lambda c, e: ["tier daily: write key can ListObjects"]
    )
    code, out = run(["keycheck"], capsys, monkeypatch, env=env)
    assert code == EXIT_KEYCHECK_WARNINGS
    assert "write key can ListObjects" in out.out
    assert "all write keys" not in out.out


def test_serve_passes_state_dir(capsys, monkeypatch, tmp_path):
    seen = {}

    def fake_serve(config, environ, state_dir, **kw):
        seen["state_dir"] = state_dir
        return 0

    monkeypatch.setattr(service, "serve", fake_serve)
    env = {"BL_CONFIG": EXAMPLE, "BL_STATE_DIR": str(tmp_path)}
    code, _ = run(["serve"], capsys, monkeypatch, env=env)
    assert code == EXIT_OK and seen["state_dir"] == tmp_path


def test_healthcheck_port_from_config_then_env_then_default(capsys, monkeypatch):
    ports = []
    monkeypatch.setattr(health, "healthcheck_cli", lambda port: ports.append(port) or 0)
    run(["healthcheck"], capsys, monkeypatch, env={"BL_CONFIG": EXAMPLE, "HEALTH_PORT": "9999"})
    assert ports[-1] == 8080  # the config loads: its health.port wins
    run(["healthcheck", "--config", "/nope.yml"], capsys, monkeypatch, env={"HEALTH_PORT": "9999"})
    assert ports[-1] == 9999
    monkeypatch.delenv("HEALTH_PORT")
    run(["healthcheck", "--config", "/nope.yml"], capsys, monkeypatch)
    assert ports[-1] == 8080


def test_version(capsys, monkeypatch):
    code, out = run(["version"], capsys, monkeypatch)
    assert code == EXIT_OK
    assert out.out.strip() == get_version()


def test_version_includes_revision(capsys, monkeypatch):
    monkeypatch.setenv("BL_BUILD_REVISION", "abcdef0123456789")
    code, out = run(["version"], capsys, monkeypatch)
    assert code == EXIT_OK
    assert out.out.strip() == f"{get_version()} (rev abcdef012345)"
    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == f"backup-ledger-agent {version_string()}"


def test_run_once_logs_version_line(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("BL_BUILD_REVISION", "abcdef0123456789")
    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: _result())
    monkeypatch.setattr(outbox.OutboxSender, "process_once", lambda self: 0)
    env = {"BL_STATE_DIR": str(tmp_path / "st"), "BL_CONFIG": EXAMPLE}
    _, out = run(["run", "--once"], capsys, monkeypatch, env=env)
    lines = [ln for ln in out.err.splitlines() if "backup-ledger agent" in ln]
    assert lines and f"backup-ledger agent {get_version()} (rev abcdef012345): job=" in lines[0]


def _unwritable_state_dir(tmp_path):
    state = tmp_path / "ro"
    state.mkdir()
    state.chmod(0o500)
    return state


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
@pytest.mark.parametrize("command", [["run", "--once"], ["serve"]])
def test_unwritable_state_dir_fails_at_startup(command, capsys, monkeypatch, tmp_path):
    state = _unwritable_state_dir(tmp_path)
    monkeypatch.setattr(run_mod, "run_once", lambda *a, **k: pytest.fail("must not run"))
    monkeypatch.setattr(service, "serve", lambda *a, **k: pytest.fail("must not serve"))
    try:
        code, out = run(
            command, capsys, monkeypatch, env={"BL_CONFIG": EXAMPLE, "BL_STATE_DIR": str(state)}
        )
    finally:
        state.chmod(0o700)
    assert code == EXIT_FAILED
    assert f"uid {os.getuid()}" in out.err and f"gid {os.getgid()}" in out.err
    assert str(state) in out.err and "not writable" in out.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_config_validate_does_not_check_the_state_dir(capsys, monkeypatch, tmp_path):
    state = _unwritable_state_dir(tmp_path)
    try:
        code, _ = run(
            ["config", "validate"],
            capsys,
            monkeypatch,
            env={"BL_CONFIG": EXAMPLE, "BL_STATE_DIR": str(state)},
        )
    finally:
        state.chmod(0o700)
    assert code == EXIT_OK
