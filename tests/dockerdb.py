# ruff: noqa: S603, S607
"""One Docker database container per image per test session, shared by the integration tests.

Starting a MySQL/MariaDB/PostgreSQL container costs 5-15 s, so the session fixtures in
``tests/conftest.py`` start each image once; every test creates its own database (and
roles) inside the shared server, so tests stay independent.
"""

import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from tests.sources.conftest import write_docker_wrappers


def docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@dataclass
class DbServer:
    """A running database container published on a loopback port."""

    kind: str  # "postgres" | "mysql" | "mariadb"
    image: str
    name: str
    port: int
    tools: dict[str, str]
    password: str = "pw"

    @property
    def client(self) -> str:
        return "mariadb" if self.kind == "mariadb" else "mysql"

    def unique(self, prefix: str) -> str:
        """A name unique within this server, safe as a database or role identifier."""
        return f"{prefix}_{uuid.uuid4().hex[:8]}"

    def exec_argv(self, statement: str, database: str | None = None) -> list[str]:
        if self.kind == "postgres":
            argv = ["psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1"]
            if database:
                argv += ["-d", database]
            return [*argv, "-c", statement]
        argv = [self.client, "-uroot", f"-p{self.password}", "-h127.0.0.1"]
        if database:
            argv.append(database)
        return [*argv, "-e", statement]

    def try_sql(self, statement: str, database: str | None = None) -> bool:
        return (
            subprocess.run(
                ["docker", "exec", self.name, *self.exec_argv(statement, database)],
                capture_output=True,
            ).returncode
            == 0
        )

    def sql(self, statement: str, database: str | None = None) -> None:
        proc = subprocess.run(
            ["docker", "exec", self.name, *self.exec_argv(statement, database)],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(f"{self.kind} setup SQL failed: {proc.stderr[-500:]}")

    def wrappers(self, directory: Path) -> Path:
        """Client-tool wrapper scripts (psql/pg_dump or mysql/mariadb dumps) for this image."""
        write_docker_wrappers(directory, self.image, self.tools)
        return directory


_SPECS = {
    "postgres": ("postgres:17", "5432", ["-e", "POSTGRES_PASSWORD=pw"], 90),
    "mysql": ("mysql:8", "3306", ["-e", "MYSQL_ROOT_PASSWORD=pw"], 120),
    "mariadb": ("mariadb:11", "3306", ["-e", "MARIADB_ROOT_PASSWORD=pw"], 120),
}
_TOOLS = {
    "postgres": {"psql": "psql", "pg_dump": "pg_dump"},
    "mysql": {"mysqldump": "mysqldump", "mysql": "mysql"},
    "mariadb": {"mariadb-dump": "mariadb-dump", "mariadb": "mariadb"},
}


def start_db(kind: str) -> DbServer:
    image, internal, env, tries = _SPECS[kind]
    name = f"bl-test-{kind}-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            *env,
            "-p",
            f"127.0.0.1::{internal}",
            image,
        ],
        check=True,
        capture_output=True,
    )
    try:
        out = subprocess.run(
            ["docker", "port", name, f"{internal}/tcp"], check=True, capture_output=True, text=True
        ).stdout
        server = DbServer(
            kind=kind,
            image=image,
            name=name,
            port=int(out.strip().splitlines()[0].rsplit(":", 1)[1]),
            tools=_TOOLS[kind],
        )
        # These images restart once during init: wait for a connection, let the restart
        # happen, then wait for a repeatable one.
        for settle in (True, False):
            for _ in range(tries):
                if server.try_sql("SELECT 1"):
                    break
                time.sleep(1)
            else:
                raise AssertionError(f"{image} did not become ready")
            if settle:
                time.sleep(3)
        return server
    except BaseException:
        stop_db(name)
        raise


def stop_db(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
