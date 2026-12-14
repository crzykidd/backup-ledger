"""``mysql`` primitive: ``mysqldump`` / ``mariadb-dump`` over the network (design §4.2.1)."""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from backup_ledger.agent.sources._util import (
    failure,
    private_tempdir,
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
from backup_ledger.common.config import MysqlSource

DUMP_TIMEOUT_S = 6 * 3600
DUMP_FLAGS = [
    "--single-transaction",
    "--routines",
    "--triggers",
    "--events",
    "--no-tablespaces",
    "--hex-blob",
]


def _which(name: str, ctx: SourceContext) -> str | None:
    """Look ``name`` up on ``$BL_MYSQL_BIN_DIR`` (tests/overrides), else the client PATH."""
    override = ctx.environ.get("BL_MYSQL_BIN_DIR") or os.environ.get("BL_MYSQL_BIN_DIR")
    if override:
        p = Path(override) / name
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(name, path="/usr/local/bin:/usr/bin:/bin")


def _client_path(ctx: SourceContext) -> str:
    override = ctx.environ.get("BL_MYSQL_BIN_DIR") or os.environ.get("BL_MYSQL_BIN_DIR")
    base = "/usr/local/bin:/usr/bin:/bin"
    return f"{override}:{base}" if override else base


@dataclass(frozen=True)
class MysqlConnection:
    """Tools, environment and connection arguments shared by ``collect`` and ``check``."""

    dump_tool: str
    client: str
    env: dict[str, str]
    conn: list[str]
    secrets: list[str]


def mysql_connection(cfg: MysqlSource, ctx: SourceContext) -> MysqlConnection:
    password = ctx.environ.get(cfg.password_env)
    if password is None:
        raise SourceError(f"environment variable {cfg.password_env} is not set")
    dump_tool = MysqlPrimitive._resolve_dump_tool(cfg, ctx)
    client = MysqlPrimitive._resolve_client(dump_tool, ctx)
    env = tool_env({"MYSQL_PWD": password}, path=_client_path(ctx))
    conn = [f"--host={cfg.host}", f"--port={cfg.port}", f"--user={cfg.user}"]
    return MysqlConnection(dump_tool, client, env, conn, [password])


def write_client_options(tmp: Path) -> Path:
    """Connection options in a mode-600 file keep them out of argv (the password travels
    in ``MYSQL_PWD``)."""
    opts = tmp / "client.cnf"
    opts.write_text("[client]\nprotocol=tcp\n")
    opts.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return opts


def dump_argv(my: MysqlConnection, cfg: MysqlSource, opts: Path, *extra: str) -> list[str]:
    return [
        my.dump_tool,
        f"--defaults-file={opts}",
        *my.conn,
        *DUMP_FLAGS,
        *cfg.extra_args,
        *extra,
        cfg.database,
    ]


class MysqlPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "mysql"
    config_model: ClassVar[type[MysqlSource]] = MysqlSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: MysqlSource = config
        my = mysql_connection(cfg, ctx)
        dump_tool, client, env, conn, secrets = my.dump_tool, my.client, my.env, my.conn, my.secrets

        server_version = self._server_version(client, conn, env, secrets)

        out = staging_dir / f"{cfg.database}.sql"
        with private_tempdir() as tmp:
            opts = write_client_options(tmp)
            argv = dump_argv(my, cfg, opts)
            res = run_process(argv, env=env, timeout=DUMP_TIMEOUT_S, stdout_path=out)
        name = Path(dump_tool).name
        if res.timed_out:
            raise SourceError(f"{name} timed out")
        if res.returncode != 0:
            raise failure(name, res, secrets)
        if out.stat().st_size == 0:
            raise SourceError(f"{name} produced no output")

        ver = run_process([dump_tool, "--version"], env=env, timeout=30)
        files = hash_tree(staging_dir)
        ctx.log.info("mysql dump done: %d file(s), %d bytes", len(files), out.stat().st_size)
        return CollectResult(
            files=files,
            meta={
                "server_version": server_version,
                "dump_tool": name,
                "dump_version": ver.stdout.strip(),
                "database": cfg.database,
                "flavor": cfg.flavor,
                "file": out.name,
            },
        )

    @staticmethod
    def _resolve_dump_tool(cfg: MysqlSource, ctx: SourceContext) -> str:
        order = ["mariadb-dump"] if cfg.flavor == "mariadb" else ["mysqldump", "mariadb-dump"]
        for name in order:
            if found := _which(name, ctx):
                return found
        raise SourceError(f"{' or '.join(order)} is not installed in the agent image")

    @staticmethod
    def _resolve_client(dump_tool: str, ctx: SourceContext) -> str:
        names = ["mariadb", "mysql"] if "mariadb" in Path(dump_tool).name else ["mysql", "mariadb"]
        for name in names:
            if found := _which(name, ctx):
                return found
        raise SourceError("neither mysql nor mariadb client is installed in the agent image")

    @staticmethod
    def _server_version(
        client: str, conn: list[str], env: dict[str, str], secrets: list[str]
    ) -> str:
        argv = [client, *conn, "--batch", "--skip-column-names", "-e", "SELECT VERSION()"]
        res = run_process(argv, env=env, timeout=60)
        if res.timed_out:
            raise SourceError("timed out querying the MySQL server version")
        if res.returncode != 0:
            raise failure("querying the MySQL server version", res, secrets)
        return res.stdout.strip()

    def restore_steps(self, meta: dict[str, Any]) -> str:
        db = meta.get("database", "<database>")
        dump = meta.get("file", f"{db}.sql")
        client = "mariadb" if meta.get("flavor") == "mariadb" else "mysql"
        return f"1. Create an empty database {db}.\n2. {client} {db} < {dump}\n3. Start the app."
