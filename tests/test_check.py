# ruff: noqa: E501, S603, S607
"""Unit tests for ``backup-ledger-agent check`` (fakes for psql/pg_dump/mysql clients)."""

import logging
import os
import sqlite3
from pathlib import Path

import pytest
import yaml

from backup_ledger.agent import check
from backup_ledger.agent.cli import EXIT_CONFIG, EXIT_FAILED, EXIT_KEYCHECK_WARNINGS, EXIT_OK, main
from backup_ledger.agent.sources.base import SourceContext
from backup_ledger.common.config import (
    CommandSource,
    DirSource,
    FilesSource,
    MysqlSource,
    PostgresSource,
    SqliteSource,
)

from .conftest import base_config

PASSWORD = "pw-s3cret-xyz"
IS_ROOT = os.geteuid() == 0


def ctx(environ=None, state_dir=None) -> SourceContext:
    return SourceContext(
        job="j",
        run_id="check",
        environ=environ or {},
        log=logging.getLogger("t"),
        state_dir=state_dir,
    )


# --- postgres ------------------------------------------------------------------------

FAKE_PSQL = """#!/bin/bash
python3 - "$@" <<'PY'
import json, os, sys
open("{bin}/psql.json", "w").write(json.dumps({{"argv": sys.argv[1:], "PGPASSWORD": os.environ.get("PGPASSWORD")}}))
PY
[ -f "{bin}/psql_fail" ] && {{ cat "{bin}/psql_fail" >&2; exit 2; }}
cat "{bin}/answer"
"""

FAKE_PG_DUMP = """#!/bin/bash
echo "pg_dump (PostgreSQL) $(cat {bin}/client_version)"
"""


@pytest.fixture
def pg_bin(tmp_path: Path) -> Path:
    b = tmp_path / "pgbin"
    b.mkdir()
    (b / "answer").write_text("version|170002\ntotal|12\ndenied|0\n")
    (b / "client_version").write_text("17.2")
    for name, tpl in (("psql", FAKE_PSQL), ("pg_dump", FAKE_PG_DUMP)):
        p = b / name
        p.write_text(tpl.replace("{bin}", str(b)).replace("{{", "{").replace("}}", "}"))
        p.chmod(0o755)
    return b


def pg_cfg(**kw) -> PostgresSource:
    base = {
        "name": "db",
        "type": "postgres",
        "host": "db.example.com",
        "database": "appdb",
        "user": "backup_ro",
        "password_env": "PG_PW",
        "pg_major": 17,
    }
    return PostgresSource(**{**base, **kw})


def pg_ctx(b: Path) -> SourceContext:
    return ctx({"PG_PW": PASSWORD, "BL_PG_BIN_DIR": str(b)})


def test_postgres_ok(pg_bin):
    res = check.check_postgres(pg_cfg(), pg_ctx(pg_bin))
    assert res.status == check.OK
    assert "server PostgreSQL 17.2, pg_dump 17, 12 of 12" in res.summary
    import json

    rec = json.loads((pg_bin / "psql.json").read_text())
    assert rec["PGPASSWORD"] == PASSWORD and PASSWORD not in " ".join(rec["argv"])
    assert "-d" in rec["argv"] and "appdb" in rec["argv"]


def test_postgres_client_older_than_server_fails(pg_bin):
    (pg_bin / "answer").write_text("version|180001\ntotal|3\ndenied|0\n")
    res = check.check_postgres(pg_cfg(), pg_ctx(pg_bin))
    assert res.status == check.FAIL
    assert any("older than server 18" in d for d in res.details)


def test_postgres_older_server_ok(pg_bin):
    (pg_bin / "answer").write_text("version|150010\ntotal|3\ndenied|0\n")
    assert check.check_postgres(pg_cfg(), pg_ctx(pg_bin)).status == check.OK


def test_postgres_unreadable_tables_fail_and_are_listed(pg_bin):
    (pg_bin / "answer").write_text(
        "version|170002\ntotal|12\ndenied|7\nname|public.a\nname|public.b\n"
    )
    res = check.check_postgres(pg_cfg(), pg_ctx(pg_bin))
    assert res.status == check.FAIL
    assert "5 of 12" in res.summary
    assert "cannot read: public.a" in res.details and "cannot read: public.b" in res.details
    assert "... and 5 more" in res.details
    assert any("pg_read_all_data" in d for d in res.details)


def test_postgres_empty_database_warns(pg_bin):
    (pg_bin / "answer").write_text("version|170002\ntotal|0\ndenied|0\n")
    assert check.check_postgres(pg_cfg(), pg_ctx(pg_bin)).status == check.WARN


def test_postgres_connect_error_fails_redacted(pg_bin):
    (pg_bin / "psql_fail").write_text(f"FATAL: password authentication failed {PASSWORD}\n")
    res = check.check_postgres(pg_cfg(), pg_ctx(pg_bin))
    assert res.status == check.FAIL and res.summary == "cannot query the database"
    assert any("authentication failed" in d for d in res.details)
    cfg = {**base_config(), "sources": [pg_cfg().model_dump(mode="json")]}
    # redaction in the driver
    from backup_ledger.common.config import AgentConfig

    agent_cfg = AgentConfig.model_validate(cfg)
    out = check.check_sources(
        agent_cfg, {"PG_PW": PASSWORD, "BL_PG_BIN_DIR": str(pg_bin)}, only="db"
    )
    assert PASSWORD not in "\n".join(check.format_result(out[0]))


def test_postgres_garbled_answer_fails(pg_bin):
    (pg_bin / "answer").write_text("hello\n")
    assert check.check_postgres(pg_cfg(), pg_ctx(pg_bin)).status == check.FAIL


def test_postgres_missing_password_and_tools(pg_bin, tmp_path):
    res = check.check_postgres(pg_cfg(), ctx({"BL_PG_BIN_DIR": str(pg_bin)}))
    assert res.status == check.FAIL and "PG_PW" in res.summary
    res = check.check_postgres(pg_cfg(), ctx({"PG_PW": "x", "BL_PG_BIN_DIR": str(tmp_path)}))
    assert res.status == check.FAIL and "not found" in res.summary


# --- mysql ---------------------------------------------------------------------------

FAKE_MYSQL = """#!/bin/bash
[ -f "{bin}/client_fail" ] && {{ cat "{bin}/client_fail" >&2; exit 1; }}
cat "{bin}/server_version"
"""

FAKE_MYSQLDUMP = """#!/bin/bash
if [ "$1" = "--version" ]; then cat "{bin}/dump_version"; exit 0; fi
python3 - "$@" <<'PY'
import json, sys
open("{bin}/dump.json", "w").write(json.dumps(sys.argv[1:]))
PY
[ -f "{bin}/dump_fail" ] && {{ cat "{bin}/dump_fail" >&2; exit 2; }}
exit 0
"""


@pytest.fixture
def my_bin(tmp_path: Path) -> Path:
    b = tmp_path / "mybin"
    b.mkdir()
    (b / "server_version").write_text("8.0.36\n")
    (b / "dump_version").write_text("mysqldump  Ver 8.0.36 for Linux on x86_64\n")
    for name, tpl in (("mysql", FAKE_MYSQL), ("mysqldump", FAKE_MYSQLDUMP)):
        p = b / name
        p.write_text(tpl.replace("{bin}", str(b)).replace("{{", "{").replace("}}", "}"))
        p.chmod(0o755)
    return b


def my_cfg(**kw) -> MysqlSource:
    base = {
        "name": "db",
        "type": "mysql",
        "host": "db.example.com",
        "database": "appdb",
        "user": "backup_ro",
        "password_env": "MY_PW",
    }
    return MysqlSource(**{**base, **kw})


def my_ctx(b: Path) -> SourceContext:
    return ctx({"MY_PW": PASSWORD, "BL_MYSQL_BIN_DIR": str(b)})


def test_mysql_ok_and_dry_dump_args(my_bin):
    import json

    res = check.check_mysql(my_cfg(), my_ctx(my_bin))
    assert res.status == check.OK
    assert "server 8.0.36, mysqldump 8.0" in res.summary and "succeeded" in res.summary
    argv = json.loads((my_bin / "dump.json").read_text())
    assert "--where=1=0" in argv and "--single-transaction" in argv and "--events" in argv
    assert argv[-1] == "appdb"
    assert PASSWORD not in " ".join(argv)


def test_mysql_no_grant_fails_with_redacted_detail(my_bin):
    (my_bin / "dump_fail").write_text(
        f"mysqldump: Got error: 1044: Access denied for user 'backup_ro' to database 'appdb' {PASSWORD}\n"
    )
    res = check.check_mysql(my_cfg(), my_ctx(my_bin))
    assert res.status == check.FAIL
    assert any("Access denied" in d for d in res.details)
    assert PASSWORD not in "\n".join(res.details)


def test_mysql_connect_failure(my_bin):
    (my_bin / "client_fail").write_text("ERROR 1045 (28000): Access denied\n")
    res = check.check_mysql(my_cfg(), my_ctx(my_bin))
    assert res.status == check.FAIL and res.summary == "cannot connect to the database"
    assert not (my_bin / "dump.json").exists()


def test_mysql_client_older_major_fails_minor_warns(my_bin):
    (my_bin / "server_version").write_text("9.1.0\n")
    assert check.check_mysql(my_cfg(), my_ctx(my_bin)).status == check.FAIL
    (my_bin / "server_version").write_text("8.4.0\n")
    assert check.check_mysql(my_cfg(), my_ctx(my_bin)).status == check.WARN


def test_mysql_family_mismatch_warns(my_bin):
    (my_bin / "server_version").write_text("11.4.2-MariaDB-ubu2404\n")
    res = check.check_mysql(my_cfg(), my_ctx(my_bin))
    assert res.status == check.WARN and any("flavor" in d for d in res.details)


def test_mysql_mariadb_versions_parse():
    assert check._version_pair("mariadb-dump from 11.4.3-MariaDB, client 10.19 for Linux") == (
        11,
        4,
    )
    assert check._version_pair("mysqldump  Ver 10.19 Distrib 10.11.6-MariaDB, for debian") == (
        10,
        11,
    )


def test_mysql_missing_tools_and_password(my_bin, tmp_path):
    assert check.check_mysql(my_cfg(), ctx({"BL_MYSQL_BIN_DIR": str(my_bin)})).status == check.FAIL
    empty = tmp_path / "empty"
    empty.mkdir()
    res = check.check_mysql(my_cfg(), ctx({"MY_PW": "x", "BL_MYSQL_BIN_DIR": str(empty)}))
    # falls back to PATH lookups; either missing tools or a failed connection is a FAIL
    assert res.status == check.FAIL


# --- sqlite --------------------------------------------------------------------------


def test_sqlite_ok_missing_and_corrupt(tmp_path):
    db = tmp_path / "app.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    cfg = SqliteSource(name="s", type="sqlite", path=str(db))
    res = check.check_sqlite(cfg, ctx())
    assert res.status == check.OK and "quick_check ok" in res.summary
    assert (tmp_path / "app.db").stat().st_size > 0 and sorted(os.listdir(tmp_path)) == ["app.db"]

    missing = SqliteSource(name="s", type="sqlite", path=str(tmp_path / "none.db"))
    assert check.check_sqlite(missing, ctx()).status == check.FAIL

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database" * 100)
    res = check.check_sqlite(SqliteSource(name="s", type="sqlite", path=str(bad)), ctx())
    assert res.status == check.FAIL


# --- files ---------------------------------------------------------------------------


def files_cfg(path: Path, **kw) -> FilesSource:
    return FilesSource(name="data", type="files", path=str(path), **kw)


def make_tree(root: Path) -> None:
    (root / "a").mkdir(parents=True)
    (root / "a" / "one.txt").write_text("hello")
    (root / "two.txt").write_text("world!")
    (root / "logs").mkdir()
    (root / "logs" / "big.log").write_text("x" * 100)


def test_files_ok_counts_and_respects_exclude(tmp_path):
    root = tmp_path / "data"
    make_tree(root)
    res = check.check_files(files_cfg(root, exclude=["logs/**"]), ctx())
    assert res.status == check.OK
    assert res.summary == "2 readable file(s), 11 bytes"
    assert sorted(p.name for p in root.rglob("*")) == sorted(
        ["a", "one.txt", "two.txt", "logs", "big.log"]
    )


def test_files_not_a_directory_fails(tmp_path):
    assert check.check_files(files_cfg(tmp_path / "nope"), ctx()).status == check.FAIL


def test_files_skips_symlinks_and_other_special(tmp_path):
    root = tmp_path / "data"
    make_tree(root)
    (root / "link").symlink_to(root / "two.txt")
    res = check.check_files(files_cfg(root), ctx())
    assert res.status == check.OK and res.summary.startswith("3 readable")


@pytest.mark.skipif(IS_ROOT, reason="root can read everything")
def test_files_unreadable_fails_lists_first_20(tmp_path):
    root = tmp_path / "data"
    make_tree(root)
    locked = []
    for i in range(25):
        p = root / f"secret{i:02d}.key"
        p.write_text("s")
        p.chmod(0)
        locked.append(p)
    res = check.check_files(files_cfg(root), ctx())
    assert res.status == check.FAIL
    assert "25 unreadable" in res.summary
    listed = [d for d in res.details if d.startswith("  secret")]
    assert len(listed) == 20 and "  ... and 5 more" in res.details


@pytest.mark.skipif(IS_ROOT, reason="root can read everything")
def test_files_unreadable_dir_and_allow_unreadable(tmp_path):
    root = tmp_path / "data"
    make_tree(root)
    (root / "private").mkdir()
    (root / "private" / "x").write_text("x")
    (root / "private").chmod(0)
    (root / "app.ini").write_text("k")
    (root / "app.ini").chmod(0)
    try:
        res = check.check_files(files_cfg(root), ctx())
        assert (
            res.status == check.FAIL and "  private" in res.details and "  app.ini" in res.details
        )
        # Matching patterns (read with getattr, so the config model need not know them).
        cfg = files_cfg(root)
        object.__setattr__(cfg, "allow_unreadable", ["private/**", "app.ini"])
        res = check.check_files(cfg, ctx())
        assert res.status == check.WARN and "2 unreadable but allowed" in res.summary
        cfg2 = files_cfg(root)
        object.__setattr__(cfg2, "allow_unreadable", ["app.ini"])
        assert check.check_files(cfg2, ctx()).status == check.FAIL
        # extra_exclude removes them from the walk entirely.
        cfg3 = files_cfg(root)
        object.__setattr__(cfg3, "extra_exclude", ["private/**", "app.ini"])
        assert check.check_files(cfg3, ctx()).status == check.OK
    finally:
        (root / "private").chmod(0o700)
        (root / "app.ini").chmod(0o600)


# --- dir -----------------------------------------------------------------------------


def dir_cfg(path: Path, **kw) -> DirSource:
    return DirSource(name="d", type="dir", path=str(path), min_age=0, **kw)


def test_dir_ok_picks_newest_and_fails_when_empty(tmp_path):
    d = tmp_path / "out"
    d.mkdir()
    assert check.check_dir(dir_cfg(d, include="*.sql"), ctx()).status == check.FAIL
    (d / "old.sql").write_text("a")
    os.utime(d / "old.sql", (1, 1))
    (d / "new.sql").write_text("bb")
    res = check.check_dir(dir_cfg(d, include="*.sql"), ctx())
    assert res.status == check.OK and "1 would ship, 2 bytes" in res.summary
    assert check.check_dir(dir_cfg(tmp_path / "nope"), ctx()).status == check.FAIL


def test_dir_min_age_blocks_fresh_files(tmp_path):
    d = tmp_path / "out"
    d.mkdir()
    (d / "x.sql").write_text("a")
    cfg = DirSource(name="d", type="dir", path=str(d), min_age=3600)
    res = check.check_dir(cfg, ctx())
    assert res.status == check.FAIL and any("newer than min_age" in x for x in res.details)


def test_dir_new_since_last_uses_marker_without_writing(tmp_path):
    d = tmp_path / "out"
    d.mkdir()
    (d / "x.sql").write_text("a")
    state = tmp_path / "state"
    marker = state / "source-state" / "d.json"
    marker.parent.mkdir(parents=True)
    newer = (d / "x.sql").stat().st_mtime_ns + 10
    marker.write_text(f'{{"last_mtime_ns": {newer}}}')
    before = marker.read_text()
    res = check.check_dir(dir_cfg(d, select="new_since_last"), ctx(state_dir=state))
    assert res.status == check.WARN and "0 would ship" in res.summary
    assert marker.read_text() == before


@pytest.mark.skipif(IS_ROOT, reason="root can read everything")
def test_dir_unreadable_selected_file_fails(tmp_path):
    d = tmp_path / "out"
    d.mkdir()
    (d / "x.sql").write_text("a")
    (d / "x.sql").chmod(0)
    assert check.check_dir(dir_cfg(d), ctx()).status == check.FAIL


# --- command -------------------------------------------------------------------------


def test_command_checks(tmp_path):
    script = tmp_path / "dump.sh"
    cfg = CommandSource(name="c", type="command", run=str(script), env=["TOKEN_X"])
    assert check.check_command(cfg, ctx()).status == check.FAIL  # missing
    script.write_text('#!/bin/sh\ntouch "$BL_OUTPUT_DIR/ran"\n')
    script.chmod(0o644)
    assert "not executable" in check.check_command(cfg, ctx()).summary
    script.chmod(0o755)
    assert "TOKEN_X" in check.check_command(cfg, ctx()).summary  # env var unset
    res = check.check_command(cfg, ctx({"TOKEN_X": "v"}))
    assert res.status == check.WARN and res.summary.startswith("not checked: command sources")
    assert not (tmp_path / "ran").exists()


# --- CLI -----------------------------------------------------------------------------


def write_config(tmp_path: Path, sources: list[dict]) -> str:
    cfg = base_config()
    cfg["sources"] = sources
    path = tmp_path / "agent.yml"
    path.write_text(yaml.safe_dump(cfg))
    return str(path)


def run_cli(args, capsys, monkeypatch, env=None):
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    code = main(args)
    return code, capsys.readouterr()


def test_cli_exit_codes_and_output(tmp_path, capsys, monkeypatch):
    root = tmp_path / "data"
    make_tree(root)
    script = tmp_path / "s.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    ok_file = {"name": "data", "type": "files", "path": str(root)}
    warn_cmd = {"name": "cmd", "type": "command", "run": str(script)}
    bad_file = {"name": "gone", "type": "files", "path": str(tmp_path / "gone")}
    env = {"BL_STATE_DIR": str(tmp_path / "state")}

    cfg = write_config(tmp_path, [ok_file])
    code, out = run_cli(["check", "--config", cfg], capsys, monkeypatch, env)
    assert code == EXIT_OK
    assert out.out.splitlines()[0].startswith("OK: data (files): 3 readable file(s)")
    assert "1 ok, 0 warning(s), 0 failure(s)" in out.out

    cfg = write_config(tmp_path, [ok_file, warn_cmd])
    code, out = run_cli(["check", "--config", cfg], capsys, monkeypatch, env)
    assert code == EXIT_KEYCHECK_WARNINGS and "WARN: cmd (command)" in out.out

    cfg = write_config(tmp_path, [ok_file, warn_cmd, bad_file])
    code, out = run_cli(["check", "--config", cfg], capsys, monkeypatch, env)
    assert code == EXIT_FAILED and "FAIL: gone (files)" in out.out

    code, out = run_cli(["check", "--config", cfg, "--source", "data"], capsys, monkeypatch, env)
    assert code == EXIT_OK and "cmd" not in out.out

    code, out = run_cli(["check", "--config", cfg, "--source", "nope"], capsys, monkeypatch, env)
    assert code == EXIT_CONFIG and "no source named 'nope'" in out.err


def test_cli_bad_config_exits_2(capsys, monkeypatch):
    code, _ = run_cli(["check", "--config", "/nope.yml"], capsys, monkeypatch)
    assert code == EXIT_CONFIG


def test_check_writes_nothing(tmp_path, capsys, monkeypatch):
    root = tmp_path / "data"
    make_tree(root)
    state = tmp_path / "state"
    cfg = write_config(tmp_path, [{"name": "data", "type": "files", "path": str(root)}])
    run_cli(["check", "--config", cfg], capsys, monkeypatch, {"BL_STATE_DIR": str(state)})
    assert not state.exists()


def test_crashing_check_is_a_failure_not_a_traceback(tmp_path, monkeypatch):
    from backup_ledger.common.config import AgentConfig

    cfg = AgentConfig.model_validate(
        {**base_config(), "sources": [{"name": "data", "type": "files", "path": str(tmp_path)}]}
    )

    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setitem(check._CHECKS, "files", boom)
    (res,) = check.check_sources(cfg, {})
    assert res.status == check.FAIL and "secret detail" not in res.summary


# --- dir, folder mode ----------------------------------------------------------------


def _komodo_tree(tmp_path: Path, marker_age_s: float = 3600) -> Path:
    import time

    d = tmp_path / "backups"
    d.mkdir()
    done = d / "2026-12-12_00-00-00"
    done.mkdir()
    (done / "User.gz").write_text("x")
    (done / "COMPLETE").write_text("{}")
    t = time.time() - marker_age_s
    os.utime(done / "COMPLETE", (t, t))
    running = d / "2026-12-13_00-00-00"
    running.mkdir()
    (running / "STARTED").write_text("")
    (d / "Stats.gz").write_text("stray")
    return d


def folder_cfg(path: Path, **kw) -> DirSource:
    return dir_cfg(
        path, select_type="dir", include="????-??-??_??-??-??", complete_marker="COMPLETE", **kw
    )


def test_dir_folder_mode_reports_the_pick_marker_and_age(tmp_path):
    d = _komodo_tree(tmp_path)
    res = check.check_dir(folder_cfg(d, max_age=36 * 3600), ctx())
    assert res.status == check.OK
    assert "1 eligible folder(s), 1 would ship" in res.summary
    assert "1 incomplete" in res.summary
    text = "\n".join(res.details)
    assert "would pick folder 2026-12-12_00-00-00 (COMPLETE present), 1h old" in text
    assert "within max_age 36h" in text


def test_dir_folder_mode_fails_when_older_than_max_age(tmp_path):
    d = _komodo_tree(tmp_path, marker_age_s=3 * 86400)
    res = check.check_dir(folder_cfg(d, max_age=36 * 3600), ctx())
    assert res.status == check.FAIL
    assert "own backup has not run" in "\n".join(res.details)


def test_dir_folder_mode_fails_without_a_complete_folder(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    (d / "2026-12-13_00-00-00").mkdir()
    res = check.check_dir(folder_cfg(d), ctx())
    assert res.status == check.FAIL
    assert "1 without COMPLETE" in res.summary


@pytest.mark.skipif(IS_ROOT, reason="root can read everything")
def test_dir_folder_mode_lists_unreadable_files(tmp_path):
    d = _komodo_tree(tmp_path)
    (d / "2026-12-12_00-00-00" / "User.gz").chmod(0)
    try:
        res = check.check_dir(folder_cfg(d), ctx())
    finally:
        (d / "2026-12-12_00-00-00" / "User.gz").chmod(0o600)
    assert res.status == check.FAIL
    assert "2026-12-12_00-00-00/User.gz" in "\n".join(res.details)
