"""Report payload (design §5.3) and the on-disk outbox (§5.4).

The agent only *writes* final reports here; sending them is the outbox sender's job.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from croniter import croniter

from backup_ledger.common.redaction import cap_error
from backup_ledger.common.state import atomic_write, format_ts
from backup_ledger.common.units import format_duration
from backup_ledger.common.version import get_version

if TYPE_CHECKING:
    from backup_ledger.agent.run import RunResult
    from backup_ledger.common.config import AgentConfig

API_REVISION = 1


def outbox_dir(state_dir: Path) -> Path:
    return state_dir / "outbox"


def write_outbox(state_dir: Path, report: dict[str, Any]) -> Path:
    """Write ``<run_id>.json`` atomically with mode 600. Returns its path."""
    directory = outbox_dir(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / f"{report['run_id']}.json"
    atomic_write(path, (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return path


def next_run_at(config: AgentConfig, after: datetime, tz: Any = UTC) -> datetime | None:
    """The next cron tick after ``after`` (jitter not included), or None without a schedule."""
    if config.schedule is None:
        return None
    return croniter(config.schedule, after.astimezone(tz)).get_next(datetime).astimezone(UTC)


def build_report(
    config: AgentConfig,
    result: RunResult,
    *,
    overlaps: int,
    next_run_at: datetime | None,
    timezone: str = "UTC",
) -> dict[str, Any]:
    """The §5.3 payload. ``result.status`` may be ``running`` for the start report.

    ``overlaps`` is the number of ticks skipped since the previous report (the design's
    list of tick times is not available to ``run_once``).
    """
    uploads = [
        {k: u[k] for k in ("tier", "bucket", "object_key", "etag") if k in u}
        for u in result.uploads
    ]
    bundle = (
        {"bytes": result.bundle_bytes, "uploads": uploads}
        if result.status == "uploaded" or (result.status == "failed" and uploads)
        else None
    )
    error = result.error
    if error is None and result.warnings and result.status != "failed":
        error = cap_error("; ".join(result.warnings))
    return {
        "api_revision": API_REVISION,
        "job": config.job,
        "run_id": result.run_id,
        "status": result.status,
        "host": socket.gethostname(),
        "agent_version": get_version(),
        "recipe": config.recipe,
        "started_at": format_ts(result.started_at),
        "ended_at": None if result.status == "running" else format_ts(result.ended_at),
        "schedule": config.schedule,
        "timezone": timezone,
        "next_run_at": format_ts(next_run_at) if next_run_at else None,
        "tiers": list(config.destination.tiers.configured()),
        "upload": {
            "skip_unchanged": config.upload.skip_unchanged,
            "max_upload_age": format_duration(config.upload.max_upload_age),
        },
        "overlaps": overlaps,
        "content_hash": result.content_hash,
        "sources": result.sources,
        "bundle": bundle,
        "unchanged_since": result.unchanged_since if result.status == "unchanged" else None,
        "error": error,
    }
