"""``postgres`` primitive: ``pg_dump`` over the network as a read-only role (design §4.2.1)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from backup_ledger.agent.sources._util import (
    failure,
    redact,
    run_process,
    tool_env,
)
from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    hash_tree,
)
from backup_ledger.common.config import PostgresSource

DEFAULT_BIN_ROOT = "/usr/lib/postgresql"
CONNECT_TIMEOUT_S = "15"
DUMP_TIMEOUT_S = 6 * 3600
# Recent pg_dump releases (17.6, 16.10, 15.14 and later) put a random restrict token
# in every plain dump, which would make each run look changed and defeat skip-unchanged.
# A fixed key keeps the dump reproducible; see docs/decisions.md.
RESTRICT_KEY = "backupledger"


def pg_bin_dir(pg_major: int, ctx: SourceContext) -> Path:
    """``$BL_PG_BIN_DIR`` (tests/overrides), else ``/usr/lib/postgresql/<major>/bin``."""
    override = ctx.environ.get("BL_PG_BIN_DIR") or os.environ.get("BL_PG_BIN_DIR")
    return Path(override) if override else Path(DEFAULT_BIN_ROOT) / str(pg_major) / "bin"


@dataclass(frozen=True)
class PgConnection:
    """Tools, environment and connection arguments shared by ``collect`` and ``check``."""

    pg_dump: Path
    psql: Path
    env: dict[str, str]
    conn: list[str]
    secrets: list[str]


def pg_connection(cfg: PostgresSource, ctx: SourceContext) -> PgConnection:
    """Resolve the tools for ``cfg.pg_major`` and build the connection env and arguments."""
    password = ctx.environ.get(cfg.password_env)
    if password is None:
        raise SourceError(f"environment variable {cfg.password_env} is not set")
    bin_dir = pg_bin_dir(cfg.pg_major, ctx)
    pg_dump, psql = bin_dir / "pg_dump", bin_dir / "psql"
    for tool in (pg_dump, psql):
        if not tool.is_file():
            raise SourceError(f"{tool.name} for PostgreSQL {cfg.pg_major} not found")
    env = tool_env(
        {"PGPASSWORD": password, "PGCONNECT_TIMEOUT": CONNECT_TIMEOUT_S},
        path=f"{bin_dir}:/usr/bin:/bin",
    )
    conn = ["-h", cfg.host, "-p", str(cfg.port), "-U", cfg.user, "--no-password"]
    return PgConnection(pg_dump, psql, env, conn, [password])


class PostgresPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "postgres"
    config_model: ClassVar[type[PostgresSource]] = PostgresSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: PostgresSource = config
        pg = pg_connection(cfg, ctx)
        pg_dump, psql, env, conn, secrets = pg.pg_dump, pg.psql, pg.env, pg.conn, pg.secrets

        server_num = self._server_version_num(psql, conn, cfg, env, secrets)
        server_major = server_num // 10000
        if server_major > cfg.pg_major:
            raise SourceError(
                f"server is PostgreSQL {server_major}, pg_major is {cfg.pg_major}; "
                f"set pg_major >= {server_major}"
            )

        ext = "sql" if cfg.format == "plain" else "dump"
        out = staging_dir / f"{cfg.database}.{ext}"
        fmt = "p" if cfg.format == "plain" else "c"
        argv = [str(pg_dump), *conn, "-d", cfg.database, "-F", fmt, "-f", str(out)]
        if fmt == "p" and self._supports_restrict_key(pg_dump, env):
            argv.append(f"--restrict-key={RESTRICT_KEY}")
        argv += cfg.extra_args
        res = run_process(argv, env=env, timeout=DUMP_TIMEOUT_S)
        if res.timed_out:
            raise SourceError("pg_dump timed out")
        if res.returncode != 0:
            raise failure("pg_dump", res, secrets)
        if not out.is_file() or out.stat().st_size == 0:
            raise SourceError("pg_dump produced no output")

        ver = run_process([str(pg_dump), "--version"], env=env, timeout=30)
        files = hash_tree(staging_dir)
        ctx.log.info("postgres dump done: %d file(s), %d bytes", len(files), out.stat().st_size)
        return CollectResult(
            files=files,
            meta={
                "server_version": f"{server_major}.{server_num % 10000}"
                if server_num >= 100000
                else str(server_num),
                "server_version_num": server_num,
                "pg_dump_version": ver.stdout.strip(),
                "pg_major": cfg.pg_major,
                "database": cfg.database,
                "format": cfg.format,
                "user": cfg.user,
                "file": out.name,
            },
        )

    @staticmethod
    def _supports_restrict_key(pg_dump: Path, env: dict[str, str]) -> bool:
        res = run_process([str(pg_dump), "--help"], env=env, timeout=30)
        return res.returncode == 0 and "--restrict-key" in res.stdout

    @staticmethod
    def _server_version_num(
        psql: Path, conn: list[str], cfg: PostgresSource, env: dict[str, str], secrets: list[str]
    ) -> int:
        argv = [str(psql), *conn, "-d", cfg.database, "-X", "-At", "-c", "SHOW server_version_num"]
        res = run_process(argv, env=env, timeout=60)
        if res.timed_out:
            raise SourceError("timed out querying the PostgreSQL server version")
        if res.returncode != 0:
            raise failure("querying the PostgreSQL server version", res, secrets)
        try:
            return int(res.stdout.strip())
        except ValueError:
            raise SourceError(
                "unexpected server_version_num: " + redact(res.stdout.strip()[:100], secrets)
            ) from None

    def restore_steps(self, meta: dict[str, Any]) -> str:
        db = meta.get("database", "<database>")
        user = meta.get("user", "<app role>")
        if meta.get("format") == "custom":
            dump = meta.get("file", f"{db}.dump")
            return (
                f"1. Create an empty database {db} owned by the app role.\n"
                f"2. pg_restore --no-owner --role={user} -d {db} {dump}\n"
                "3. Start the app."
            )
        dump = meta.get("file", f"{db}.sql")
        return (
            f"1. Create an empty database {db} owned by the app role ({user}).\n"
            f"2. psql -v ON_ERROR_STOP=1 -d {db} -f {dump}\n"
            "3. Start the app."
        )
