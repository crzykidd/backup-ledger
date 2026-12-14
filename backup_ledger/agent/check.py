"""``check``: a read-only preflight for every source (design §4.12).

``keycheck`` proves the bucket keys; this proves the *sources*: that each database
accepts the configured role and the selected client tool can dump it, that SQLite files
open, and that the agent's uid can read every file the ``files`` and ``dir`` sources will
copy. It writes nothing: no staging, no state, no uploads, no reports, no bucket calls.

Each source gets one verdict: ``OK``, ``WARN`` (works, but something deserves a look) or
``FAIL`` (a real run would fail or produce an incomplete backup). Detail lines never
contain secret values.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from backup_ledger.agent.sources import command as command_src
from backup_ledger.agent.sources import dir as dir_src
from backup_ledger.agent.sources._util import private_tempdir, run_process
from backup_ledger.agent.sources.base import SourceContext, SourceError
from backup_ledger.agent.sources.files import is_excluded
from backup_ledger.agent.sources.mysql import (
    dump_argv,
    mysql_connection,
    write_client_options,
)
from backup_ledger.agent.sources.postgres import pg_connection
from backup_ledger.common import redaction
from backup_ledger.common.config import (
    AgentConfig,
    CommandSource,
    DirSource,
    FilesSource,
    MysqlSource,
    PostgresSource,
    SqliteSource,
)
from backup_ledger.common.units import format_duration

log = logging.getLogger("backup_ledger.check")

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"
MAX_LISTED = 20  # unreadable paths printed before "... and N more"
QUERY_TIMEOUT_S = 60
MYSQL_DRY_DUMP_TIMEOUT_S = 600

#: One psql round trip: version, how many user tables/sequences, and which the role
#: cannot read (``has_table_privilege`` is true for superusers and ``pg_read_all_data``).
PG_QUERY = """
WITH t AS (
  SELECT n.nspname, c.relname,
         CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'SELECT,USAGE')
              ELSE has_table_privilege(c.oid, 'SELECT') END AS ok
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE c.relkind IN ('r', 'p', 'm', 'S')
     AND n.nspname <> 'information_schema'
     AND n.nspname !~ '^pg_'
)
SELECT 'version', current_setting('server_version_num')
UNION ALL SELECT 'total', count(*)::text FROM t
UNION ALL SELECT 'denied', count(*)::text FROM t WHERE NOT ok
UNION ALL (SELECT 'name', format('%I.%I', nspname, relname) FROM t WHERE NOT ok
           ORDER BY nspname, relname LIMIT 5)
"""


@dataclass
class CheckResult:
    source: str
    type: str
    status: str = OK
    summary: str = ""
    details: list[str] = field(default_factory=list)

    def escalate(self, status: str) -> None:
        order = (OK, WARN, FAIL)
        if order.index(status) > order.index(self.status):
            self.status = status


def _fail(res: CheckResult, summary: str, *details: str) -> CheckResult:
    res.status, res.summary = FAIL, summary
    res.details.extend(details)
    return res


# --- postgres ------------------------------------------------------------------------


def _major_of_pg_dump(version_output: str) -> int | None:
    m = re.search(r"\)\s*(\d+)", version_output) or re.search(r"(\d+)", version_output)
    return int(m.group(1)) if m else None


def check_postgres(cfg: PostgresSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "postgres")
    try:
        pg = pg_connection(cfg, ctx)
        argv = [
            str(pg.psql), *pg.conn, "-d", cfg.database, "-X", "-At", "-F", "|",
            "-v", "ON_ERROR_STOP=1", "-c", PG_QUERY,
        ]  # fmt: skip
        out = run_process(argv, env=pg.env, timeout=QUERY_TIMEOUT_S)
        if out.timed_out:
            return _fail(res, "timed out connecting to the database")
        if out.returncode != 0:
            return _fail(res, "cannot query the database", *_tail_lines(out.stderr, pg.secrets))
        ver = run_process([str(pg.pg_dump), "--version"], env=pg.env, timeout=30)
    except SourceError as exc:
        return _fail(res, str(exc))

    rows: dict[str, list[str]] = {}
    for line in out.stdout.splitlines():
        tag, _, value = line.partition("|")
        rows.setdefault(tag, []).append(value)
    try:
        server_num = int(rows["version"][0])
        total = int(rows["total"][0])
        denied = int(rows["denied"][0])
    except (KeyError, ValueError, IndexError):
        return _fail(res, "unexpected answer from the database", *_tail_lines(out.stdout, []))
    server_major = server_num // 10000
    server_minor = server_num % 10000 if server_num >= 100000 else 0
    client_major = _major_of_pg_dump(ver.stdout) or cfg.pg_major
    res.summary = (
        f"server PostgreSQL {server_major}.{server_minor}, pg_dump {client_major}, "
        f"{total - denied} of {total} tables and sequences readable"
    )
    if client_major < server_major:
        res.escalate(FAIL)
        res.details.append(
            f"pg_dump {client_major} is older than server {server_major}; set pg_major >= "
            f"{server_major}"
        )
    if denied:
        res.escalate(FAIL)
        res.details.append(
            f"role {cfg.user} cannot read {denied} table(s) or sequence(s) in {cfg.database}; "
            "grant pg_read_all_data (PostgreSQL 14+) or SELECT on them"
        )
        res.details.extend(f"cannot read: {name}" for name in rows.get("name", []))
        if denied > len(rows.get("name", [])):
            res.details.append(f"... and {denied - len(rows.get('name', []))} more")
    if total == 0:
        res.escalate(WARN)
        res.details.append("no user tables found; is database " + cfg.database + " the right one?")
    if cfg.extra_args:
        res.details.append("extra_args (schema or table filters) are not applied to this check")
    return res


# --- mysql / mariadb -----------------------------------------------------------------


def _version_pair(text: str) -> tuple[int, int] | None:
    m = (
        re.search(r"Distrib\s+(\d+)\.(\d+)", text)
        or re.search(r"\bfrom\s+(\d+)\.(\d+)", text)
        or re.search(r"\bVer\s+(\d+)\.(\d+)", text)
        or re.search(r"(\d+)\.(\d+)", text)
    )
    return (int(m.group(1)), int(m.group(2))) if m else None


def _family(text: str) -> str:
    return "mariadb" if "mariadb" in text.lower() else "mysql"


def check_mysql(cfg: MysqlSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "mysql")
    try:
        my = mysql_connection(cfg, ctx)
        ver_q = run_process(
            [my.client, *my.conn, "--batch", "--skip-column-names", "-e", "SELECT VERSION()"],
            env=my.env,
            timeout=QUERY_TIMEOUT_S,
        )
        if ver_q.timed_out:
            return _fail(res, "timed out connecting to the database")
        if ver_q.returncode != 0:
            return _fail(
                res, "cannot connect to the database", *_tail_lines(ver_q.stderr, my.secrets)
            )
        tool_ver = run_process([my.dump_tool, "--version"], env=my.env, timeout=30)
        with private_tempdir() as tmp:
            opts = write_client_options(tmp)
            # The real dump command with every row filtered out: it exercises the connect,
            # SELECT, SHOW VIEW, TRIGGER, EVENT and routine access a dump needs.
            dry = run_process(
                dump_argv(my, cfg, opts, "--where=1=0"),
                env=my.env,
                timeout=MYSQL_DRY_DUMP_TIMEOUT_S,
                stdout_path=Path(os.devnull),
            )
    except SourceError as exc:
        return _fail(res, str(exc))

    server = ver_q.stdout.strip()
    tool_name = Path(my.dump_tool).name
    tool_pair, server_pair = _version_pair(tool_ver.stdout), _version_pair(server)
    res.summary = f"server {server}, {tool_name} {_fmt_pair(tool_pair)}"
    if tool_pair and server_pair:
        if _family(tool_name) != _family(server):
            res.escalate(WARN)
            res.details.append(
                f"{tool_name} is the {_family(tool_name)} dump tool but the server is "
                f"{_family(server)}; set flavor to match the server if the dump has problems"
            )
        elif tool_pair[0] < server_pair[0]:
            res.escalate(FAIL)
            res.details.append(
                f"{tool_name} {_fmt_pair(tool_pair)} is older than server {_fmt_pair(server_pair)}"
            )
        elif tool_pair < server_pair:
            res.escalate(WARN)
            res.details.append(
                f"{tool_name} {_fmt_pair(tool_pair)} is older than server {_fmt_pair(server_pair)}"
            )
    if dry.timed_out:
        res.escalate(FAIL)
        res.details.append("the test dump timed out")
    elif dry.returncode != 0:
        res.escalate(FAIL)
        res.details.append(
            f"a test dump of {cfg.database} (no rows) failed: the role needs SELECT, "
            "SHOW VIEW, TRIGGER, EVENT and routine access"
        )
        res.details.extend(_tail_lines(dry.stderr, my.secrets))
    else:
        res.summary += f", test dump of {cfg.database} (no rows) succeeded"
    return res


def _fmt_pair(pair: tuple[int, int] | None) -> str:
    return f"{pair[0]}.{pair[1]}" if pair else "?"


# --- sqlite --------------------------------------------------------------------------


def check_sqlite(cfg: SqliteSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "sqlite")
    path = Path(cfg.path)
    if not path.is_file():
        return _fail(res, f"SQLite database not found at {cfg.path}")
    if not os.access(path, os.R_OK):
        return _fail(res, f"{cfg.path} is not readable by the agent's user")
    try:
        conn = sqlite3.connect(
            f"file:{quote(str(path))}?mode=ro", uri=True, timeout=cfg.busy_timeout
        )
    except sqlite3.Error as exc:
        return _fail(res, f"cannot open {cfg.path} read-only ({exc})", _SQLITE_HINT)
    try:
        rows = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    except sqlite3.Error as exc:
        return _fail(res, f"cannot read {cfg.path} ({exc})", _SQLITE_HINT)
    finally:
        conn.close()
    if rows != ["ok"]:
        return _fail(res, f"quick_check failed on {path.name}", *rows[:5])
    res.summary = f"{path.name} opens read-only, quick_check ok, {path.stat().st_size} bytes"
    if mode == "wal":
        res.details.append("WAL mode: the mount must let SQLite create -wal and -shm files")
    return res


_SQLITE_HINT = (
    "the mount must allow SQLite to create its -wal and -shm lock files next to the "
    "database (a read-only mount can fail for WAL databases)"
)


# --- files ---------------------------------------------------------------------------


class _Walk:
    """The ``files`` copier's traversal, minus the copying."""

    def __init__(self, cfg: FilesSource, root: Path) -> None:
        self.cfg = cfg
        self.root_dev = root.stat().st_dev
        self.exclude = [*cfg.exclude, *getattr(cfg, "extra_exclude", [])]
        self.allow = list(getattr(cfg, "allow_unreadable", []))
        self.files = 0
        self.bytes = 0
        self.unreadable: list[str] = []
        self.allowed: list[str] = []
        self.seen: set[tuple[int, int]] = set()

    def _denied(self, rel: str, is_dir: bool) -> None:
        (self.allowed if is_excluded(rel, is_dir, self.allow) else self.unreadable).append(rel)

    def walk(self, src: Path, rel: str) -> None:
        st = src.stat()
        self.seen.add((st.st_dev, st.st_ino))
        try:
            entries = sorted(os.scandir(src), key=lambda e: e.name)
        except OSError:
            self._denied(rel.rstrip("/") or ".", True)
            return
        for entry in entries:
            self._entry(entry, f"{rel}{entry.name}")

    def _entry(self, entry: os.DirEntry[str], rel: str) -> None:
        is_link = entry.is_symlink()
        try:
            is_dir = entry.is_dir(follow_symlinks=self.cfg.follow_symlinks)
        except OSError:
            is_dir = False
        if is_excluded(rel, is_dir, self.exclude):
            return
        if is_link and not self.cfg.follow_symlinks:
            return
        if is_dir:
            try:
                st = os.stat(entry.path)
            except OSError:
                self._denied(rel, True)
                return
            if self.cfg.one_file_system and st.st_dev != self.root_dev:
                return
            if (st.st_dev, st.st_ino) in self.seen:
                return
            self.walk(Path(entry.path), rel + "/")
            return
        try:
            st = os.stat(entry.path)
        except OSError:
            self._denied(rel, False)
            return
        if not stat.S_ISREG(st.st_mode):
            return
        try:
            with open(entry.path, "rb"):
                pass
        except FileNotFoundError:
            return
        except OSError:
            self._denied(rel, False)
            return
        self.files += 1
        self.bytes += st.st_size


def check_files(cfg: FilesSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "files")
    root = Path(cfg.path)
    if not root.is_dir():
        return _fail(res, f"files source path {cfg.path} is not a directory")
    walker = _Walk(cfg, root)
    walker.walk(root, "")
    res.summary = f"{walker.files} readable file(s), {walker.bytes} bytes"
    if walker.unreadable:
        res.escalate(FAIL)
        res.summary += f", {len(walker.unreadable)} unreadable"
        res.details.append(
            f"the agent's uid ({os.getuid()}) cannot read these; run the agent as the "
            "app's uid, or list expected ones in allow_unreadable:"
        )
        res.details.extend(_listed(walker.unreadable))
    if walker.allowed:
        res.escalate(WARN)
        res.summary += f", {len(walker.allowed)} unreadable but allowed"
        res.details.append("unreadable, matches allow_unreadable (will not be backed up):")
        res.details.extend(_listed(walker.allowed))
    return res


def _listed(paths: list[str]) -> list[str]:
    out = [f"  {p}" for p in paths[:MAX_LISTED]]
    if len(paths) > MAX_LISTED:
        out.append(f"  ... and {len(paths) - MAX_LISTED} more")
    return out


# --- dir -----------------------------------------------------------------------------


def _walk_unreadable(folder: Path, cfg: DirSource) -> tuple[int, int, list[str]]:
    """Readable file count, bytes and unreadable relative paths of a folder candidate."""
    walker = _Walk(FilesSource(name=cfg.name, type="files", path=str(folder)), folder)
    walker.walk(folder, "")
    return walker.files, walker.bytes, [f"{folder.name}/{p}" for p in walker.unreadable]


def check_dir(cfg: DirSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "dir")
    root = Path(cfg.path)
    if not root.is_dir():
        return _fail(res, f"dir source path {cfg.path} is not a directory")
    folders = cfg.select_type == "dir"
    kind = dir_src.what(cfg)
    try:
        found = dir_src.find_candidates(cfg)
    except OSError as exc:
        return _fail(res, f"cannot list {cfg.path} ({exc.strerror or exc})")
    eligible = found.eligible
    if not eligible:
        if folders and cfg.complete_marker and found.incomplete:
            return _fail(
                res,
                f"no complete folder matching {cfg.include}: {found.incomplete} without "
                f"{cfg.complete_marker} (the app's own backup has not run, or failed)",
            )
        detail = f"{found.matching} {kind}(s) match {cfg.include} but all are newer than min_age"
        return _fail(
            res,
            f"no {kind} matching {cfg.include} older than min_age {cfg.min_age}s",
            *([detail] if found.matching else []),
        )
    selected = eligible[-1:]
    if cfg.select == "new_since_last":
        state = ctx.state_dir
        marker = (
            dir_src._read_marker(dir_src.state_path(Path("."), cfg.name, state)) if state else None
        )
        if marker is not None:
            selected = [e for e in eligible if e[0] > marker]
    allow = list(getattr(cfg, "allow_unreadable", []))
    bad: list[str] = []
    allowed: list[str] = []
    total = 0
    count = 0
    for _, name in selected:
        if folders:
            n, size, unreadable = _walk_unreadable(root / name, cfg)
            count += n
            total += size
            bad.extend(unreadable)
            continue
        try:
            with open(root / name, "rb"):
                pass
            total += (root / name).stat().st_size
            count += 1
        except OSError:
            (allowed if is_excluded(name, False, allow) else bad).append(name)
    res.summary = f"{len(eligible)} eligible {kind}(s), {len(selected)} would ship, {total} bytes"
    if folders:
        res.summary += f" in {count} file(s)"
        if cfg.complete_marker:
            res.summary += f"; {found.incomplete} incomplete (no {cfg.complete_marker}) skipped"
    if selected:
        newest_ns, newest_name = selected[-1]
        if folders:
            marker_note = (
                f"{cfg.complete_marker} present" if cfg.complete_marker else "no marker required"
            )
            age = format_duration(max(0, (time.time_ns() - newest_ns) // 1_000_000_000))
            res.details.append(f"would pick folder {newest_name} ({marker_note}), {age} old")
    if not selected:
        res.details.append(f"no new {kind} since the last run (a run would report nothing to ship)")
        res.escalate(WARN)
    too_old = dir_src.max_age_message(cfg, eligible[-1][0])
    if too_old:
        res.escalate(FAIL)
        res.details.append(too_old)
    elif cfg.max_age is not None and selected:
        res.details.append(f"within max_age {format_duration(cfg.max_age)}")
    if bad:
        res.escalate(FAIL)
        res.details.append(f"the agent's uid ({os.getuid()}) cannot read:")
        res.details.extend(_listed(bad))
    if allowed:
        res.escalate(WARN)
        res.details.append("unreadable, matches allow_unreadable:")
        res.details.extend(_listed(allowed))
    return res


# --- command -------------------------------------------------------------------------


def check_command(cfg: CommandSource, ctx: SourceContext) -> CheckResult:
    res = CheckResult(cfg.name, "command")
    script = Path(cfg.run)
    if not script.is_file():
        return _fail(res, f"script {cfg.run} does not exist")
    if not os.access(script, os.X_OK):
        return _fail(res, f"script {cfg.run} is not executable")
    missing = [n for n in cfg.env if n not in ctx.environ]
    if missing:
        return _fail(
            res, "environment variable(s) listed in env are not set: " + ", ".join(missing)
        )
    res.status = WARN
    res.summary = "not checked: command sources are only exercised by a real run"
    res.details.append("script exists and is executable; it was not run")
    res.details.extend(command_src.script_warnings(script))
    return res


# --- driver --------------------------------------------------------------------------

_CHECKS: dict[str, Callable[..., CheckResult]] = {
    "postgres": check_postgres,
    "mysql": check_mysql,
    "sqlite": check_sqlite,
    "files": check_files,
    "dir": check_dir,
    "command": check_command,
}


def _tail_lines(text: str, secrets: list[str]) -> list[str]:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()][-5:]
    return [redaction.redact(ln, secrets)[:300] for ln in lines]


def check_sources(
    config: AgentConfig,
    environ: Mapping[str, str],
    *,
    only: str | None = None,
    state_dir: Path | None = None,
) -> list[CheckResult]:
    """Check each source (or just ``only``). Raises ``KeyError`` for an unknown name."""
    sources = [s for s in config.sources if only is None or s.name == only]
    if only is not None and not sources:
        raise KeyError(only)
    secrets = redaction.secret_values(config, environ)
    results: list[CheckResult] = []
    for source in sources:
        ctx = SourceContext(
            job=config.job, run_id="check", environ=environ, log=log, state_dir=state_dir
        )
        try:
            result = _CHECKS[source.type](source, ctx)
        except Exception as exc:  # noqa: BLE001 - one broken source must not hide the others
            result = _fail(
                CheckResult(source.name, source.type), f"check crashed ({type(exc).__name__})"
            )
        result.summary = redaction.redact(result.summary, secrets)
        result.details = [redaction.redact(d, secrets) for d in result.details]
        results.append(result)
    return results


def format_result(result: CheckResult) -> list[str]:
    lines = [f"{result.status}: {result.source} ({result.type}): {result.summary}"]
    lines.extend(f"  {d}" if not d.startswith("  ") else d for d in result.details)
    return lines


def exit_status(results: list[CheckResult]) -> str:
    statuses = {r.status for r in results}
    return FAIL if FAIL in statuses else WARN if WARN in statuses else OK
