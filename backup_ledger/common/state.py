"""Agent state: ``state_dir/state.json``, written atomically (design §4.1).

Timestamps are ISO-8601 UTC strings (``2026-12-14T03:00:12Z``) so the health endpoint
and the report builder read them without conversion.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger("backup_ledger.state")

STATE_FILE = "state.json"


def check_state_dir_writable(state_dir: Path) -> str | None:
    """Return a clear problem description if ``state_dir`` cannot be written, else None.

    Creates the directory if it can. A fresh bind mount is usually root-owned, so the
    message names the uid/gid the agent runs as.
    """
    who = f"uid {os.getuid()}, gid {os.getgid()}"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe = state_dir / f".write-test-{os.getpid()}"
        probe.write_text("")
        probe.unlink()
    except OSError as exc:
        return (
            f"state directory {state_dir} is not writable by the agent ({who}): "
            f"{exc.strerror or type(exc).__name__}. If it is a bind mount, create it on "
            "the host owned by that uid (install -d -m 700 -o <uid> -g <gid> <dir>), or "
            "set the container's user: to the directory's owner"
        )
    return None


def format_ts(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


class LastRun(BaseModel):
    run_id: str
    status: str
    started_at: str
    ended_at: str
    error: str | None = None


class LastUpload(BaseModel):
    run_id: str
    at: str
    content_hash: str
    bytes: int
    object_keys: dict[str, str] = Field(default_factory=dict)
    # [{"tier", "bucket", "object_key"}], what an `unchanged` report points at.
    uploads: list[dict[str, Any]] = Field(default_factory=list)


class AgentState(BaseModel):
    last_run: LastRun | None = None
    last_upload: LastUpload | None = None
    tier_last_upload: dict[str, str] = Field(default_factory=dict)
    # Hash seen on the most recent run (uploaded or not), and when it last differed.
    last_content_hash: str | None = None
    last_change_at: str | None = None
    recipients_fp: str | None = None
    tiers_fp: str | None = None
    # Sizes of the last run, used for the free-space estimate.
    last_staged_bytes: int | None = None


def state_path(state_dir: Path) -> Path:
    return state_dir / STATE_FILE


def load_state(state_dir: Path) -> AgentState:
    """Read the state file; a missing or corrupt file gives an empty state."""
    path = state_path(state_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return AgentState()
    except OSError as exc:
        log.warning("cannot read %s (%s); starting from empty state", path, exc.strerror)
        return AgentState()
    try:
        return AgentState.model_validate(json.loads(raw))
    except (ValueError, ValidationError):
        log.warning("%s is corrupt; starting from empty state", path)
        return AgentState()


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` via a temp file in the same directory and a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def save_state(state_dir: Path, state: AgentState) -> None:
    payload = json.dumps(state.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    atomic_write(state_path(state_dir), payload.encode("utf-8"))
