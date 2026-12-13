# ruff: noqa: E501, S603, S607
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.postgres import PostgresPrimitive
from backup_ledger.common.config import PostgresSource

FAKE_PSQL = """#!/bin/bash
python3 - "$@" <<'PY'
import json, os, sys
rec = {{"argv": sys.argv[1:], "PGPASSWORD": os.environ.get("PGPASSWORD"), "env": sorted(os.environ)}}
open("{bin}/psql.json", "w").write(json.dumps(rec))
PY
[ -f "{bin}/psql_fail" ] && {{ cat "{bin}/psql_fail" >&2; exit 2; }}
cat "{bin}/server_version_num"
"""

FAKE_PG_DUMP = """#!/bin/bash
if [ "$1" = "--version" ]; then echo "pg_dump (PostgreSQL) 17.2"; exit 0; fi
if [ "$1" = "--help" ]; then [ -f "{bin}/has_restrict" ] && echo "  --restrict-key=KEY"; exit 0; fi
python3 - "$@" <<'PY'
import json, os, sys
open("{bin}/pg_dump.json", "w").write(json.dumps({{"argv": sys.argv[1:], "PGPASSWORD": os.environ.get("PGPASSWORD")}}))
PY
out=""
while [ $# -gt 0 ]; do [ "$1" = "-f" ] && out="$2"; shift; done
[ -f "{bin}/dump_fail" ] && {{ cat "{bin}/dump_fail" >&2; exit 1; }}
echo "-- dump" > "$out"
"""

PASSWORD = "pw-s3cret-xyz"


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    b = tmp_path / "pgbin"
    b.mkdir()
    (b / "server_version_num").write_text("170002\n")
    psql = b / "psql"
    psql.write_text(FAKE_PSQL.replace("{bin}", str(b)).replace("{{", "{").replace("}}", "}"))
    dump = b / "pg_dump"
    dump.write_text(FAKE_PG_DUMP.replace("{bin}", str(b)).replace("{{", "{").replace("}}", "}"))
    for p in (psql, dump):
        p.chmod(0o755)
    return b


def cfg(**kw) -> PostgresSource:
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


def ctx_for(make_ctx, fake_bin: Path):
    return make_ctx({"PG_PW": PASSWORD, "BL_PG_BIN_DIR": str(fake_bin)})


def test_plain_dump(fake_bin, staging, make_ctx):
    res = PostgresPrimitive().collect(
        cfg(extra_args=["--no-owner"]), staging, ctx_for(make_ctx, fake_bin)
    )
    assert [f.path for f in res.files] == ["appdb.sql"]
    assert res.meta["database"] == "appdb"
    assert res.meta["format"] == "plain"
    assert res.meta["user"] == "backup_ro"
    assert res.meta["server_version"] == "17.2"
    assert "17.2" in res.meta["pg_dump_version"]
    rec = json.loads((fake_bin / "pg_dump.json").read_text())
    argv = rec["argv"]
    assert argv[argv.index("-h") + 1] == "db.example.com"
    assert argv[argv.index("-p") + 1] == "5432"
    assert argv[argv.index("-U") + 1] == "backup_ro"
    assert "--no-password" in argv
    assert argv[argv.index("-F") + 1] == "p"
    assert "--no-owner" in argv
    assert rec["PGPASSWORD"] == PASSWORD
    assert PASSWORD not in " ".join(argv)
    ps = json.loads((fake_bin / "psql.json").read_text())
    assert PASSWORD not in " ".join(ps["argv"])
    assert "SHOW server_version_num" in ps["argv"]


def test_custom_format_extension(fake_bin, staging, make_ctx):
    res = PostgresPrimitive().collect(cfg(format="custom"), staging, ctx_for(make_ctx, fake_bin))
    assert [f.path for f in res.files] == ["appdb.dump"]
    argv = json.loads((fake_bin / "pg_dump.json").read_text())["argv"]
    assert argv[argv.index("-F") + 1] == "c"


def test_env_is_minimal(fake_bin, staging, make_ctx, monkeypatch):
    monkeypatch.setenv("BL_DAILY_KEY", "storage-secret")
    PostgresPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    env = json.loads((fake_bin / "psql.json").read_text())["env"]
    assert "BL_DAILY_KEY" not in env
    assert "PGPASSWORD" in env


def test_server_newer_than_pg_major_fails(fake_bin, staging, make_ctx):
    (fake_bin / "server_version_num").write_text("180001\n")
    with pytest.raises(SourceError) as ei:
        PostgresPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert str(ei.value) == "server is PostgreSQL 18, pg_major is 17; set pg_major >= 18"
    assert not (fake_bin / "pg_dump.json").exists()


def test_older_server_ok(fake_bin, staging, make_ctx):
    (fake_bin / "server_version_num").write_text("140010\n")
    res = PostgresPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert res.meta["server_version"] == "14.10"


def test_error_is_redacted(fake_bin, staging, make_ctx):
    (fake_bin / "dump_fail").write_text(f"connection failed using password {PASSWORD}\n")
    with pytest.raises(SourceError) as ei:
        PostgresPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert PASSWORD not in str(ei.value)
    assert "[REDACTED]" in str(ei.value)
    assert "pg_dump failed (exit 1)" in str(ei.value)


def test_psql_error_is_redacted(fake_bin, staging, make_ctx):
    (fake_bin / "psql_fail").write_text(f"FATAL: password authentication failed {PASSWORD}\n")
    with pytest.raises(SourceError) as ei:
        PostgresPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert PASSWORD not in str(ei.value)
    assert "authentication failed" in str(ei.value)


def test_missing_password_env(fake_bin, staging, make_ctx):
    with pytest.raises(SourceError, match="PG_PW"):
        PostgresPrimitive().collect(cfg(), staging, make_ctx({"BL_PG_BIN_DIR": str(fake_bin)}))


def test_missing_tools(tmp_path, staging, make_ctx):
    with pytest.raises(SourceError, match="not found"):
        PostgresPrimitive().collect(
            cfg(), staging, make_ctx({"PG_PW": "x", "BL_PG_BIN_DIR": str(tmp_path / "none")})
        )


def test_restore_steps():
    p = PostgresPrimitive()
    plain = p.restore_steps({"database": "appdb", "user": "app", "format": "plain"})
    assert "psql -v ON_ERROR_STOP=1 -d appdb -f appdb.sql" in plain
    custom = p.restore_steps(
        {"database": "appdb", "user": "app", "format": "custom", "file": "appdb.dump"}
    )
    assert "pg_restore --no-owner --role=app -d appdb appdb.dump" in custom


# --- integration ---------------------------------------------------------------------


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0  # noqa: S603, S607
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.integration
@pytest.mark.skipif(not _docker_ok(), reason="Docker not available")
def test_integration_postgres17(tmp_path, staging, make_ctx):
    from tests.sources.conftest import write_docker_wrappers

    write_docker_wrappers(tmp_path / "wrap", "postgres:17", {"psql": "psql", "pg_dump": "pg_dump"})
    name = f"bl-test-pg-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_PASSWORD=pw",
            "-p",
            "127.0.0.1::5432",
            "postgres:17",
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = (
            subprocess.run(
                ["docker", "port", name, "5432/tcp"], check=True, capture_output=True, text=True
            )
            .stdout.strip()
            .splitlines()[0]
            .rsplit(":", 1)[1]
        )
        ctx = make_ctx({"PG_PW": "pw", "BL_PG_BIN_DIR": str(tmp_path / "wrap")})
        c = cfg(host="127.0.0.1", port=int(port), database="postgres", user="postgres")
        res = None
        for _ in range(60):
            try:
                res = PostgresPrimitive().collect(c, staging, ctx)
                break
            except SourceError:
                time.sleep(1)
        assert res is not None
        assert res.files[0].path == "postgres.sql"
        assert res.meta["server_version"].startswith("17.")
        assert "PostgreSQL" in (staging / "postgres.sql").read_text()
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_fixed_restrict_key_only_when_supported_and_plain(fake_bin, staging, make_ctx):
    def argv_of(**kw):
        PostgresPrimitive().collect(cfg(**kw), staging, ctx_for(make_ctx, fake_bin))
        return json.loads((fake_bin / "pg_dump.json").read_text())["argv"]

    assert not any(a.startswith("--restrict-key") for a in argv_of())
    (fake_bin / "has_restrict").write_text("")
    assert "--restrict-key=backupledger" in argv_of()
    assert not any(a.startswith("--restrict-key") for a in argv_of(format="custom"))
