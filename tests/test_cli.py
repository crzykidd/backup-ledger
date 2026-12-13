import yaml

from backup_ledger.agent.cli import EXIT_CONFIG, EXIT_NOT_IMPLEMENTED, EXIT_OK, main
from backup_ledger.common.version import get_version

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


def test_unimplemented_commands_exit_70(capsys, monkeypatch):
    for args in (["run", "--once"], ["serve"], ["healthcheck"]):
        code, out = run(args, capsys, monkeypatch)
        assert code == EXIT_NOT_IMPLEMENTED
        assert "not implemented in this build" in out.err


def test_version(capsys, monkeypatch):
    code, out = run(["version"], capsys, monkeypatch)
    assert code == EXIT_OK
    assert out.out.strip() == get_version()
