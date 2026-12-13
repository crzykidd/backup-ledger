# ruff: noqa: E501, S603, S607
import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.mysql import MysqlPrimitive
from backup_ledger.common.config import MysqlSource

PASSWORD = "my-s3cret-pw"

FAKE_CLIENT = """#!/bin/bash
python3 - "$@" <<'PY'
import json, os, sys
open("{bin}/client.json", "w").write(json.dumps({{"argv": sys.argv[1:], "MYSQL_PWD": os.environ.get("MYSQL_PWD")}}))
PY
[ -f "{bin}/client_fail" ] && {{ cat "{bin}/client_fail" >&2; exit 1; }}
echo "8.0.36"
"""

FAKE_DUMP = """#!/bin/bash
if [ "$1" = "--version" ]; then echo "{tool} Ver 10.19 for Linux"; exit 0; fi
python3 - "$@" <<'PY'
import json, os, sys
open("{bin}/{tool}.json", "w").write(json.dumps({{"argv": sys.argv[1:], "MYSQL_PWD": os.environ.get("MYSQL_PWD"), "env": sorted(os.environ)}}))
PY
[ -f "{bin}/dump_fail" ] && {{ cat "{bin}/dump_fail" >&2; exit 2; }}
echo "-- sql dump"
"""


def install(b: Path, name: str, template: str) -> None:
    p = b / name
    text = template.replace("{bin}", str(b)).replace("{tool}", name)
    p.write_text(text.replace("{{", "{").replace("}}", "}"))
    p.chmod(0o755)


@pytest.fixture
def fake_bin(tmp_path: Path) -> Path:
    b = tmp_path / "mybin"
    b.mkdir()
    return b


def cfg(**kw) -> MysqlSource:
    base = {
        "name": "db",
        "type": "mysql",
        "host": "db.example.com",
        "database": "appdb",
        "user": "backup_ro",
        "password_env": "MY_PW",
    }
    return MysqlSource(**{**base, **kw})


def ctx_for(make_ctx, b: Path):
    return make_ctx({"MY_PW": PASSWORD, "BL_MYSQL_BIN_DIR": str(b)})


def test_mysql_dump_args_and_password(fake_bin, staging, make_ctx):
    install(fake_bin, "mysqldump", FAKE_DUMP)
    install(fake_bin, "mysql", FAKE_CLIENT)
    res = MysqlPrimitive().collect(
        cfg(extra_args=["--skip-add-locks"]), staging, ctx_for(make_ctx, fake_bin)
    )
    assert [f.path for f in res.files] == ["appdb.sql"]
    assert (staging / "appdb.sql").read_text().startswith("-- sql dump")
    assert res.meta["dump_tool"] == "mysqldump"
    assert res.meta["database"] == "appdb"
    assert res.meta["server_version"] == "8.0.36"
    assert "Ver 10.19" in res.meta["dump_version"]
    rec = json.loads((fake_bin / "mysqldump.json").read_text())
    argv = rec["argv"]
    for flag in (
        "--single-transaction",
        "--routines",
        "--triggers",
        "--events",
        "--no-tablespaces",
        "--hex-blob",
        "--skip-add-locks",
    ):
        assert flag in argv
    assert argv[-1] == "appdb"
    assert argv[0].startswith("--defaults-file=")
    assert "--host=db.example.com" in argv and "--user=backup_ro" in argv
    assert rec["MYSQL_PWD"] == PASSWORD
    assert PASSWORD not in " ".join(argv)
    assert not Path(argv[0].split("=", 1)[1]).exists()
    client = json.loads((fake_bin / "client.json").read_text())
    assert PASSWORD not in " ".join(client["argv"])
    assert "SELECT VERSION()" in client["argv"]


def test_mariadb_flavor_uses_mariadb_dump(fake_bin, staging, make_ctx):
    install(fake_bin, "mariadb-dump", FAKE_DUMP)
    install(fake_bin, "mariadb", FAKE_CLIENT)
    install(fake_bin, "mysqldump", FAKE_DUMP)
    res = MysqlPrimitive().collect(cfg(flavor="mariadb"), staging, ctx_for(make_ctx, fake_bin))
    assert res.meta["dump_tool"] == "mariadb-dump"
    assert not (fake_bin / "mysqldump.json").exists()


def test_mysql_falls_back_to_mariadb_dump(fake_bin, staging, make_ctx):
    install(fake_bin, "mariadb-dump", FAKE_DUMP)
    install(fake_bin, "mariadb", FAKE_CLIENT)
    res = MysqlPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert res.meta["dump_tool"] == "mariadb-dump"


def test_no_dump_tool(fake_bin, staging, make_ctx):
    with pytest.raises(SourceError, match="not installed"):
        MysqlPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))


def test_error_redacted(fake_bin, staging, make_ctx):
    install(fake_bin, "mysqldump", FAKE_DUMP)
    install(fake_bin, "mysql", FAKE_CLIENT)
    (fake_bin / "dump_fail").write_text(f"mysqldump: Got error: Access denied ({PASSWORD})\n")
    with pytest.raises(SourceError) as ei:
        MysqlPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert PASSWORD not in str(ei.value)
    assert "Access denied" in str(ei.value)


def test_version_query_error_redacted(fake_bin, staging, make_ctx):
    install(fake_bin, "mysqldump", FAKE_DUMP)
    install(fake_bin, "mysql", FAKE_CLIENT)
    (fake_bin / "client_fail").write_text(f"ERROR 1045 using {PASSWORD}\n")
    with pytest.raises(SourceError) as ei:
        MysqlPrimitive().collect(cfg(), staging, ctx_for(make_ctx, fake_bin))
    assert PASSWORD not in str(ei.value)
    assert "[REDACTED]" in str(ei.value)


def test_missing_password_env(fake_bin, staging, make_ctx):
    with pytest.raises(SourceError, match="MY_PW"):
        MysqlPrimitive().collect(cfg(), staging, make_ctx({}))


def test_restore_steps():
    p = MysqlPrimitive()
    assert "mysql appdb < appdb.sql" in p.restore_steps({"database": "appdb"})
    assert "mariadb appdb < appdb.sql" in p.restore_steps(
        {"database": "appdb", "flavor": "mariadb"}
    )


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
@pytest.mark.parametrize(
    ("image", "flavor", "root_env", "db_env", "tools"),
    [
        (
            "mysql:8",
            "mysql",
            "MYSQL_ROOT_PASSWORD",
            "MYSQL_DATABASE",
            {"mysqldump": "mysqldump", "mysql": "mysql"},
        ),
        (
            "mariadb:11",
            "mariadb",
            "MARIADB_ROOT_PASSWORD",
            "MARIADB_DATABASE",
            {"mariadb-dump": "mariadb-dump", "mariadb": "mariadb"},
        ),
    ],
)
def test_integration_mysql_family(
    tmp_path, image, flavor, root_env, db_env, tools, staging, make_ctx
):
    from tests.sources.conftest import write_docker_wrappers

    write_docker_wrappers(tmp_path / "wrap", image, tools)
    name = f"bl-test-my-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            f"{root_env}=pw",
            "-e",
            f"{db_env}=app",
            "-p",
            "127.0.0.1::3306",
            image,
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = (
            subprocess.run(
                ["docker", "port", name, "3306/tcp"], check=True, capture_output=True, text=True
            )
            .stdout.strip()
            .splitlines()[0]
            .rsplit(":", 1)[1]
        )
        ctx = make_ctx({"MY_PW": "pw", "BL_MYSQL_BIN_DIR": str(tmp_path / "wrap")})
        c = cfg(host="127.0.0.1", port=int(port), database="app", user="root", flavor=flavor)
        res = None
        for _ in range(90):
            try:
                res = MysqlPrimitive().collect(c, staging, ctx)
                break
            except SourceError:
                time.sleep(2)
        assert res is not None
        assert res.files[0].path == "app.sql"
        assert "CREATE" in (staging / "app.sql").read_text() or res.files[0].size > 0
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
