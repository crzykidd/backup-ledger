"""Report payloads for tests, built with the agent's own ``build_report`` when possible."""

from __future__ import annotations

import copy
import uuid
from typing import Any

SAMPLE: dict[str, Any] = {
    "api_revision": 1,
    "job": "forgejo",
    "run_id": "6f1c2c8e-0000-4000-8000-000000000001",
    "status": "uploaded",
    "host": "app-host-1",
    "agent_version": "0.1.0",
    "recipe": "forgejo-postgres",
    "started_at": "2026-12-14T03:00:12Z",
    "ended_at": "2026-12-14T03:02:40Z",
    "schedule": "30 3 * * *",
    "timezone": "UTC",
    "next_run_at": "2026-12-15T03:30:00Z",
    "tiers": ["daily", "weekly"],
    "upload": {"skip_unchanged": True, "max_upload_age": "24h"},
    "overlaps": 0,
    "content_hash": "sha256:" + "9a" * 32,
    "sources": [
        {"name": "db", "type": "postgres", "status": "ok", "bytes": 48211933, "files": 1},
        {"name": "data", "type": "files", "status": "ok", "bytes": 912334112, "files": 18234},
    ],
    "bundle": {
        "bytes": 301223344,
        "uploads": [
            {
                "tier": "daily",
                "bucket": "backups-example-daily",
                "object_key": "forgejo/daily/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age",
                "etag": '"abc"',
            },
            {
                "tier": "weekly",
                "bucket": "backups-example-weekly",
                "object_key": "forgejo/weekly/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age",
                "etag": '"abc"',
            },
        ],
    },
    "unchanged_since": None,
    "error": None,
}


def report(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(SAMPLE)
    data.update(changes)
    return data


def unchanged_report(since_run_id: str, **changes: Any) -> dict[str, Any]:
    return report(
        run_id=str(uuid.uuid4()),
        status="unchanged",
        bundle=None,
        sources=[],
        unchanged_since={
            "run_id": since_run_id,
            "uploaded_at": "2026-12-14T03:02:40Z",
            "bytes": 301223344,
            "uploads": [
                {
                    "tier": "daily",
                    "bucket": "backups-example-daily",
                    "object_key": "forgejo/daily/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age",
                }
            ],
        },
        **changes,
    )
