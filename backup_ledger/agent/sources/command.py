"""``command`` primitive: run an operator script with a scrubbed env (design §4.2.3)."""

from __future__ import annotations

import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, ClassVar

from backup_ledger.agent.sources._util import (
    SAFE_PATH,
    ensure_non_dumpable,
    redact,
    run_process,
    secret_values,
    tail,
)
from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    find_empty_dirs,
    hash_tree,
)
from backup_ledger.common.config import CommandSource

KILL_GRACE_S = 10.0
GENERIC_RESTORE = "restore notes not provided for this source"


def build_env(
    cfg: CommandSource, staging_dir: Path, ctx: SourceContext, home: Path
) -> dict[str, str]:
    """Exactly the allowed names; never ``ctx.environ`` whole."""
    env = {
        "PATH": SAFE_PATH,
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "BL_OUTPUT_DIR": str(staging_dir),
        "BL_JOB": ctx.job,
        "BL_RUN_ID": ctx.run_id,
    }
    if "TZ" in ctx.environ:
        env["TZ"] = ctx.environ["TZ"]
    for name in cfg.env:
        if name not in ctx.environ:
            raise SourceError(f"environment variable {name} listed in env is not set")
        env[name] = ctx.environ[name]
    return env


def script_warnings(script: Path) -> list[str]:
    st = script.stat()
    out: list[str] = []
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        out.append("script is group- or world-writable; mount it read-only")
    elif os.access(script, os.W_OK):
        out.append("script is writable by the agent's user; mount it read-only")
    return out


class CommandPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "command"
    config_model: ClassVar[type[CommandSource]] = CommandSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: CommandSource = config
        script = Path(cfg.run)
        if not script.is_file():
            raise SourceError(f"script {cfg.run} does not exist")
        if not os.access(script, os.X_OK):
            raise SourceError(f"script {cfg.run} is not executable")
        warnings = script_warnings(script)
        ensure_non_dumpable()

        secrets = secret_values(ctx.environ, cfg.env)
        started = time.monotonic()
        with (
            tempfile.TemporaryDirectory(prefix="bl-home-") as home,
            tempfile.TemporaryDirectory(prefix="bl-cwd-") as cwd,
        ):
            env = build_env(cfg, staging_dir, ctx, Path(home))
            res = run_process(
                [str(script)], env=env, cwd=cwd, timeout=cfg.timeout, kill_grace=KILL_GRACE_S
            )
        duration = round(time.monotonic() - started, 3)

        if res.stdout.strip():
            ctx.log.debug("script stdout: %s", redact(tail(res.stdout), secrets))
        if res.stderr.strip():
            ctx.log.debug("script stderr: %s", redact(tail(res.stderr), secrets))
        if res.timed_out:
            raise SourceError(f"script timed out after {cfg.timeout}s and was killed")
        if res.returncode != 0:
            detail = redact(tail(res.stderr), secrets)
            msg = f"script exited with code {res.returncode}"
            raise SourceError(f"{msg}: {detail}" if detail else msg)

        files = hash_tree(staging_dir)
        if not files:
            raise SourceError("script exited 0 but wrote no files to BL_OUTPUT_DIR")
        ctx.log.info(
            "command done: exit 0 in %.1fs, %d file(s), %d bytes",
            duration,
            len(files),
            sum(f.size for f in files),
        )
        return CollectResult(
            files=files,
            empty_dirs=find_empty_dirs(staging_dir),
            meta={
                "run": cfg.run,
                "exit_code": res.returncode,
                "duration_s": duration,
                "restore_notes": cfg.restore_notes,
            },
            warnings=warnings,
        )

    def restore_steps(self, meta: dict[str, Any]) -> str:
        return meta.get("restore_notes") or GENERIC_RESTORE
