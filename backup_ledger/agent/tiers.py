"""Tier ladder and the upload decision (design §4.1, §4.6).

Everything here is a pure function of local state; the agent never looks at the bucket.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: Tiers with a period; ``frequent`` is never "due" (bounded by ``max_upload_age``).
PERIODIC_TIERS = ("daily", "weekly", "long")


def job_timezone(environ: Mapping[str, str]) -> tzinfo:
    """The job's timezone: env ``TZ``, default (and fallback) UTC."""
    name = environ.get("TZ", "").strip().lstrip(":")
    if not name:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return UTC


def timezone_name(tz: tzinfo) -> str:
    return getattr(tz, "key", None) or "UTC"


def period_id(tier: str, when: datetime, tz: tzinfo) -> str:
    """The period ``when`` falls in for ``tier``: a day, an ISO week or a month, in ``tz``."""
    local = when.astimezone(tz)
    if tier == "daily":
        return local.date().isoformat()
    if tier == "weekly":
        iso = local.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if tier == "long":
        return f"{local.year}-{local.month:02d}"
    raise ValueError(f"tier '{tier}' has no period")


def due_tiers(
    configured: Sequence[str],
    last_upload: Mapping[str, datetime],
    now: datetime,
    tz: tzinfo,
) -> list[str]:
    """Periodic tiers with no successful upload in their current period, ladder order."""
    due = []
    for tier in configured:
        if tier not in PERIODIC_TIERS:
            continue
        last = last_upload.get(tier)
        if last is None or period_id(tier, last, tz) != period_id(tier, now, tz):
            due.append(tier)
    return due


@dataclass(frozen=True)
class Decision:
    upload: bool
    targets: tuple[str, ...]  # tiers to PutObject to, finest first; empty when unchanged
    changed: bool
    max_age_reached: bool
    due: tuple[str, ...]
    reasons: tuple[str, ...]


def decide(
    *,
    configured: Sequence[str],
    now: datetime,
    tz: tzinfo,
    content_hash: str,
    last_upload_hash: str | None,
    last_upload_at: datetime | None,
    tier_last_upload: Mapping[str, datetime],
    max_upload_age: int,
    skip_unchanged: bool = True,
    recipients_changed: bool = False,
    tiers_changed: bool = False,
) -> Decision:
    """The §4.6 decision table.

    ``configured`` is finest-first. With no last upload on record (lost state) the content
    counts as changed; with no per-tier record every periodic tier is due.
    """
    finest = configured[0]
    reasons: list[str] = []

    changed = False
    if not skip_unchanged:
        changed = True
        reasons.append("skip_unchanged is off")
    elif last_upload_hash is None or last_upload_at is None:
        changed = True
        reasons.append("no previous upload on record")
    else:
        if content_hash != last_upload_hash:
            changed = True
            reasons.append("content changed")
        if recipients_changed:
            changed = True
            reasons.append("recipients changed")
        if tiers_changed:
            changed = True
            reasons.append("tier set changed")

    max_age_reached = last_upload_at is None or now - last_upload_at >= timedelta(
        seconds=max_upload_age
    )
    if max_age_reached and not changed:
        reasons.append("max_upload_age reached")

    due = due_tiers(configured, tier_last_upload, now, tz)
    if due and not changed and not max_age_reached:
        reasons.append("tier due: " + ", ".join(due))

    if not (changed or max_age_reached or due):
        return Decision(False, (), False, False, (), ("unchanged and nothing due",))

    targets = [finest] + [t for t in due if t != finest]
    return Decision(True, tuple(targets), changed, max_age_reached, tuple(due), tuple(reasons))


def recipients_fingerprint(recipients: Iterable[str], recipients_file_text: str | None) -> str:
    """Stable fingerprint of the recipient set (public keys, order-insensitive)."""
    items = set(recipients)
    if recipients_file_text:
        for line in recipients_file_text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                items.add(line)
    return "sha256:" + hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()


def tiers_fingerprint(tiers: Mapping[str, str]) -> str:
    """Fingerprint of the tier set; ``tiers`` maps tier name to bucket."""
    text = "\n".join(f"{name}={bucket}" for name, bucket in sorted(tiers.items()))
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()
