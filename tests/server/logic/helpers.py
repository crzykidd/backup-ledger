"""Builders for synthetic listings and reports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backup_ledger.server.logic.listing import DeleteMarker, ObjectVersion
from backup_ledger.server.logic.verify import (
    ReportedRun,
    TierListing,
    TierSpec,
    UnchangedSince,
    UploadRef,
    VerifyInput,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
GRACE = timedelta(minutes=21)
BUCKET = "backups-example-daily"


def ver(key, size=100, age=timedelta(hours=1), latest=True, vid=None, now=NOW):
    return ObjectVersion(key, vid or f"v-{key}", size, now - age, latest)


def marker(key, age=timedelta(hours=1), latest=True, vid=None, now=NOW):
    return DeleteMarker(key, vid or f"m-{key}", now - age, latest)


def listing(tier="daily", versions=(), markers=(), bucket=None, error=None):
    return TierListing(
        tier, bucket or f"backups-example-{tier}", tuple(versions), tuple(markers), error
    )


def up(key, tier="daily", size=100, bucket=None):
    return UploadRef(tier, bucket or f"backups-example-{tier}", key, size)


def uploaded(run_id, key, size=100, age=timedelta(hours=1), tier="daily", content_hash="sha256:a"):
    return ReportedRun(
        run_id, "uploaded", NOW - age, (up(key, tier, size),), content_hash=content_hash
    )


def unchanged(
    run_id,
    ref_run,
    ref_key,
    size=100,
    age=timedelta(minutes=10),
    tier="daily",
    content_hash="sha256:a",
):
    return ReportedRun(
        run_id,
        "unchanged",
        NOW - age,
        content_hash=content_hash,
        unchanged_since=UnchangedSince(ref_run, (up(ref_key, tier, None),), size),
    )


def tiers(**intervals):
    return tuple(
        TierSpec(k, v) for k, v in (intervals or {"daily": timedelta(days=1, hours=1)}).items()
    )


def vinput(runs, listings, tier_specs=None, **kw):
    return VerifyInput(
        tiers=tier_specs or tiers(),
        runs=tuple(runs),
        listings=tuple(listings),
        now=NOW,
        grace=kw.pop("grace", GRACE),
        max_upload_age=kw.pop("max_upload_age", timedelta(hours=24)),
        **kw,
    )
