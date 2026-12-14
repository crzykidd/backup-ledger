# ruff: noqa: S603, S607
"""``check`` against real servers in Docker: a good role versus a role with no grants."""

import shutil
import subprocess
import time
import uuid

import pytest

from backup_ledger.agent import check
from backup_ledger.agent.sources.base import SourceContext
from backup_ledger.common.config import MysqlSource, PostgresSource
from tests.sources.conftest import write_docker_wrappers


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _docker_ok(), reason="Docker not available"),
]


def _ctx(environ):
    import logging

    return SourceContext(job="j", run_id="check", environ=environ, log=logging.getLogger("t"))


def _port(name: str, internal: str) -> int:
    out = subprocess.run(
        ["docker", "port", name, internal], check=True, capture_output=True, text=True
    ).stdout
    return int(out.strip().splitlines()[0].rsplit(":", 1)[1])


def _exec_ok(name: str, argv: list[str]) -> bool:
    return subprocess.run(["docker", "exec", name, *argv], capture_output=True).returncode == 0


def _wait(predicate, tries=90, delay=1.0) -> None:
    for _ in range(tries):
        if predicate():
            return
        time.sleep(delay)
    raise AssertionError("server did not become ready")


def test_postgres_good_role_vs_no_grant_role(tmp_path):
    write_docker_wrappers(tmp_path / "wrap", "postgres:17", {"psql": "psql", "pg_dump": "pg_dump"})
    name = f"bl-test-chk-pg-{uuid.uuid4().hex[:8]}"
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
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )
    try:
        # The image restarts once during init; wait for a real, repeatable connection.
        _wait(lambda: _exec_ok(name, ["psql", "-U", "postgres", "-c", "SELECT 1"]))
        time.sleep(3)
        _wait(lambda: _exec_ok(name, ["psql", "-U", "postgres", "-c", "SELECT 1"]))
        setup = (
            "CREATE TABLE public.t1 (id int); CREATE TABLE public.t2 (id int); "
            "CREATE ROLE good LOGIN PASSWORD 'pw' IN ROLE pg_read_all_data; "
            "CREATE ROLE bad LOGIN PASSWORD 'pw'; "
            "CREATE ROLE partial LOGIN PASSWORD 'pw'; GRANT SELECT ON public.t1 TO partial;"
        )
        subprocess.run(
            [
                "docker",
                "exec",
                name,
                "psql",
                "-U",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                setup,
            ],
            check=True,
            capture_output=True,
        )
        port = _port(name, "5432/tcp")
        env = {"PG_PW": "pw", "BL_PG_BIN_DIR": str(tmp_path / "wrap")}

        def run(user: str):
            cfg = PostgresSource(
                name="db", type="postgres", host="127.0.0.1", port=port,
                database="postgres", user=user, password_env="PG_PW", pg_major=17,
            )  # fmt: skip
            return check.check_postgres(cfg, _ctx(env))

        good = run("good")
        assert good.status == check.OK, good.details
        assert "server PostgreSQL 17." in good.summary

        bad = run("bad")
        assert bad.status == check.FAIL
        assert "cannot read: public.t1" in bad.details and "cannot read: public.t2" in bad.details

        partial = run("partial")
        assert partial.status == check.FAIL
        assert "cannot read: public.t2" in partial.details
        assert "cannot read: public.t1" not in partial.details

        wrong = PostgresSource(
            name="db", type="postgres", host="127.0.0.1", port=port, database="postgres",
            user="good", password_env="PG_PW_WRONG", pg_major=17,
        )  # fmt: skip
        res = check.check_postgres(wrong, _ctx({**env, "PG_PW_WRONG": "nope"}))
        assert res.status == check.FAIL and res.summary == "cannot query the database"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.mark.parametrize(
    ("image", "flavor", "root_env", "db_env", "tools"),
    [
        (
            "mysql:8", "mysql", "MYSQL_ROOT_PASSWORD", "MYSQL_DATABASE",
            {"mysqldump": "mysqldump", "mysql": "mysql"},
        ),
        (
            "mariadb:11", "mariadb", "MARIADB_ROOT_PASSWORD", "MARIADB_DATABASE",
            {"mariadb-dump": "mariadb-dump", "mariadb": "mariadb"},
        ),
    ],
)  # fmt: skip
def test_mysql_good_user_vs_no_grant_user(tmp_path, image, flavor, root_env, db_env, tools):
    write_docker_wrappers(tmp_path / "wrap", image, tools)
    name = f"bl-test-chk-my-{uuid.uuid4().hex[:8]}"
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
        ],  # fmt: skip
        check=True,
        capture_output=True,
    )
    client = "mariadb" if flavor == "mariadb" else "mysql"
    try:

        def sql(statement: str) -> bool:
            return _exec_ok(name, [client, "-uroot", "-ppw", "-h127.0.0.1", "-e", statement])

        _wait(lambda: sql("SELECT 1"), tries=120, delay=2.0)
        time.sleep(3)
        _wait(lambda: sql("SELECT 1"))
        setup = (
            "CREATE TABLE app.t1 (id int); CREATE VIEW app.v1 AS SELECT id FROM app.t1; "
            "CREATE USER 'good'@'%' IDENTIFIED BY 'pw'; "
            "GRANT SELECT, SHOW VIEW, TRIGGER, EVENT, LOCK TABLES ON app.* TO 'good'@'%'; "
            "CREATE USER 'bad'@'%' IDENTIFIED BY 'pw'; GRANT USAGE ON *.* TO 'bad'@'%'; "
            "CREATE USER 'noview'@'%' IDENTIFIED BY 'pw'; GRANT SELECT ON app.* TO 'noview'@'%';"
        )
        assert sql(setup)
        port = _port(name, "3306/tcp")
        env = {"MY_PW": "pw", "BL_MYSQL_BIN_DIR": str(tmp_path / "wrap")}

        def run(user: str):
            cfg = MysqlSource(
                name="db", type="mysql", host="127.0.0.1", port=port, database="app",
                user=user, password_env="MY_PW", flavor=flavor,
            )  # fmt: skip
            return check.check_mysql(cfg, _ctx(env))

        good = run("good")
        assert good.status in (check.OK, check.WARN), good.details
        assert "succeeded" in good.summary

        bad = run("bad")
        assert bad.status == check.FAIL, bad.summary
        assert any("denied" in d.lower() for d in bad.details)

        noview = run("noview")
        assert noview.status == check.FAIL
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
