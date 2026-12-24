"""Verification of reported runs against bucket listings (design §6.3).

Pure functions over dataclasses. The report is a claim, the listing is the evidence.

Per-run verdicts
    ``uploaded``   verified when every reported object is the *current* version in its tier
                   with the reported size.
    ``unchanged``  verified when the object named by ``unchanged_since`` is still current,
                   its size equals the size recorded when it was reported, and the earlier
                   run's ``content_hash`` equals this one's. A missing or hidden reference,
                   or a size or hash disagreement, is an inconsistency (tamper level). A
                   reference whose run was never reported is checked by key and size only
                   and ends ``not verified`` with no tamper finding.

Tier checks
    Newest current object per tier must be younger than the tier's upload interval plus
    grace. Exceeded with the latest claim being ``unchanged`` means ``stale``; with
    ``uploaded`` it means ``not verified``. If the latest final run ``failed`` no
    age verdict is made (the failure is the explanation), the ages are still reported.

Tamper-level findings (any listed run window)
    new hide/delete marker, unreported object. Inconsistencies are only raised for the
    newest ``unchanged`` run so objects expiring by lifecycle never look like tampering.

Warnings (issue #15)
    Size anomalies, kind ``anomaly``, go to ``VerifyResult.warnings``, never to
    ``findings``: they don't make a run ``not verified`` and don't fail health. Over the
    current (latest) version of each key in the tier, the newest object is flagged when
    it is more than ``factor`` times the *largest* of the previous up to 10 (a spike, not
    a ramp), or less than ``1/factor`` of their *median* (a host emptied before backup).
    At least 3 earlier objects are needed. ``factor`` None turns the check off.

Lifecycle hides (issue #14)
    When a tier's listing carries a ``LifecycleRule``, a marker is *expected pruning*
    (no finding) if the version it hid was uploaded ``hide_after`` earlier, within
    ``[hide_after - LIFECYCLE_SKEW, hide_after + slack]``. The hidden version is the
    newest version of the same key modified at or before the marker. A marker with no
    version of its key left (lifecycle already deleted it) is timed from the upload time
    in the agent's object key instead. Anything else stays ``tamper: hide marker``.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ._fmt import fmt_age
from .listing import DeleteMarker, ObjectVersion

VERIFIED = "verified"
NOT_VERIFIED = "not verified"
TAMPER = "tamper"
NOT_APPLICABLE = "n/a"

KIND_TAMPER = "tamper"  # new hide/delete marker, unreported object, hidden object
KIND_INCONSISTENT = "inconsistent"  # unchanged claim contradicts the listing
KIND_ANOMALY = "anomaly"  # size warning: newest object far larger or smaller than recent ones

FINEST_TIERS = ("frequent", "daily")
SIZE_ANOMALY_FACTOR = 3
SIZE_ANOMALY_WINDOW = 10
SIZE_ANOMALY_MIN_SAMPLES = 3
LIFECYCLE_SKEW = timedelta(hours=1)  # clock skew between agent, provider and lifecycle runs
DEFAULT_LIFECYCLE_SLACK = timedelta(days=2)  # B2 runs rules once a day and can lag

# <YYYYMMDDTHHMMSSZ>-<run_id[:8]>.tar.zst.age, the agent's object name (design §4.3)
_KEY_TIME_RE = re.compile(r"(?:^|/)(\d{8}T\d{6}Z)-[^/]*$")

_FIXED_INTERVALS = {
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
    "long": timedelta(days=31),
}


@dataclass(frozen=True)
class TierSpec:
    name: str
    upload_interval: timedelta  # how often an object must appear, including schedule slack


@dataclass(frozen=True)
class UploadRef:
    tier: str
    bucket: str
    key: str
    bytes: int | None = None


@dataclass(frozen=True)
class UnchangedSince:
    run_id: str
    uploads: tuple[UploadRef, ...] = ()
    bytes: int | None = None  # the earlier upload's encrypted size, as the agent states it


@dataclass(frozen=True)
class ReportedRun:
    run_id: str
    status: str  # running | uploaded | unchanged | failed
    received_at: datetime
    uploads: tuple[UploadRef, ...] = ()
    content_hash: str | None = None
    unchanged_since: UnchangedSince | None = None


@dataclass(frozen=True)
class LifecycleRule:
    """The provider lifecycle hide age for one tier's prefix, as the operator configured it."""

    hide_after: timedelta
    slack: timedelta = DEFAULT_LIFECYCLE_SLACK


@dataclass(frozen=True)
class TierListing:
    tier: str
    bucket: str
    versions: tuple[ObjectVersion, ...] = ()
    markers: tuple[DeleteMarker, ...] = ()
    error: str | None = None  # listing itself failed (bad key, provider error)
    lifecycle: LifecycleRule | None = None  # unset: every marker is a finding


@dataclass(frozen=True)
class VerifyInput:
    tiers: tuple[TierSpec, ...]
    runs: tuple[ReportedRun, ...]
    listings: tuple[TierListing, ...]
    now: datetime
    grace: timedelta
    max_upload_age: timedelta  # effective: min(reported, server cap)
    known_marker_ids: frozenset[str] = frozenset()  # markers already alerted/acknowledged
    unreported_grace: timedelta = timedelta(minutes=15)  # report may still be in flight
    size_anomaly_factor: float | None = SIZE_ANOMALY_FACTOR  # None: size check off


@dataclass(frozen=True)
class TierVerdict:
    tier: str
    verdict: str
    detail: str = ""


@dataclass(frozen=True)
class RunVerdict:
    run_id: str
    status: str
    verdict: str  # VERIFIED | NOT_VERIFIED | TAMPER | NOT_APPLICABLE
    detail: str = ""
    tiers: tuple[TierVerdict, ...] = ()


@dataclass(frozen=True)
class Finding:
    kind: str  # KIND_*
    detail: str  # short text, e.g. "hide marker"
    tier: str | None = None
    key: str | None = None
    at: datetime | None = None

    @property
    def reason(self) -> str:
        prefix = (
            "anomaly"
            if self.kind == KIND_ANOMALY
            else ("inconsistent" if self.kind == KIND_INCONSISTENT else "tamper")
        )
        return f"{prefix}: {self.detail}"


@dataclass(frozen=True)
class TierAge:
    tier: str
    newest_key: str | None
    newest_at: datetime | None
    age: timedelta | None
    limit: timedelta
    exceeded: bool


@dataclass(frozen=True)
class VerifyResult:
    runs: tuple[RunVerdict, ...] = ()
    findings: tuple[Finding, ...] = ()  # tamper level
    warnings: tuple[Finding, ...] = ()  # size anomalies: shown and alerted, never unhealthy
    tier_ages: tuple[TierAge, ...] = ()
    not_verified: tuple[str, ...] = ()  # reasons, worst first
    stale: str | None = None  # reason, without the "stale: " prefix
    listing_errors: tuple[str, ...] = ()
    newest_verified_upload_at: datetime | None = None
    latest_claim: RunVerdict | None = field(default=None)
    # (tier, marker version id) of markers matched to the lifecycle rule: no finding
    lifecycle_markers: frozenset[tuple[str, str]] = frozenset()

    @property
    def tamper_findings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.kind in (KIND_TAMPER, KIND_INCONSISTENT))

    @property
    def verified(self) -> bool:
        return not (self.findings or self.not_verified or self.stale or self.listing_errors)


def effective_max_upload_age(reported: timedelta | None, cap: timedelta) -> timedelta:
    return cap if reported is None else min(reported, cap)


def tier_specs(
    tier_names: tuple[str, ...] | list[str],
    max_upload_age: timedelta,
    schedule_interval: timedelta,
) -> tuple[TierSpec, ...]:
    """Upload interval per tier (§6.3): finest = max_upload_age, daily 1 d, weekly 7 d,
    long 31 d, each plus one schedule interval."""
    names = list(tier_names)
    finest = "frequent" if "frequent" in names else "daily"
    specs = []
    for name in names:
        base = max_upload_age if name == finest else _FIXED_INTERVALS.get(name, max_upload_age)
        specs.append(TierSpec(name, base + schedule_interval))
    return tuple(specs)


def finest_tier(tiers: tuple[TierSpec, ...]) -> str | None:
    names = [t.name for t in tiers]
    if "frequent" in names:
        return "frequent"
    if "daily" in names:
        return "daily"
    return names[0] if names else None


def _current(listing: TierListing, key: str) -> tuple[ObjectVersion | None, bool]:
    """``(current version or None, key_exists_at_all)``."""
    existing = [v for v in listing.versions if v.key == key]
    for v in existing:
        if v.is_latest:
            return v, True
    return None, bool(existing)


def _check_ref(
    ref: UploadRef, listings: dict[str, TierListing], expected_size: int | None
) -> tuple[str, str]:
    """Verdict for one object: VERIFIED, NOT_VERIFIED, or 'hidden' / 'missing' with detail."""
    listing = listings.get(ref.tier)
    if listing is None or listing.bucket != ref.bucket:
        return NOT_VERIFIED, f"no list key for bucket {ref.bucket}"
    if listing.error:
        return NOT_VERIFIED, f"listing {ref.tier} failed"
    current, exists = _current(listing, ref.key)
    if current is None:
        return (
            ("hidden", f"object hidden in {ref.tier}")
            if exists
            else (
                "missing",
                f"object missing in {ref.tier}",
            )
        )
    if expected_size is not None and current.size != expected_size:
        return NOT_VERIFIED, f"size mismatch in {ref.tier} ({current.size} != {expected_size})"
    return VERIFIED, ""


def _verify_uploaded(run: ReportedRun, listings: dict[str, TierListing]) -> RunVerdict:
    if not run.uploads:
        return RunVerdict(run.run_id, run.status, NOT_VERIFIED, "no uploads reported")
    tiers: list[TierVerdict] = []
    overall = VERIFIED
    detail = ""
    for ref in run.uploads:
        v, d = _check_ref(ref, listings, ref.bytes)
        if v == "hidden":
            tiers.append(TierVerdict(ref.tier, TAMPER, d))
            overall, detail = TAMPER, d
        elif v == "missing":
            tiers.append(TierVerdict(ref.tier, NOT_VERIFIED, d))
            if overall != TAMPER:
                overall, detail = NOT_VERIFIED, detail or d
        else:
            tiers.append(TierVerdict(ref.tier, v, d))
            if v == NOT_VERIFIED and overall == VERIFIED:
                overall, detail = NOT_VERIFIED, d
    return RunVerdict(run.run_id, run.status, overall, detail, tuple(tiers))


def _verify_unchanged(
    run: ReportedRun,
    by_id: dict[str, ReportedRun],
    listings: dict[str, TierListing],
    finder: list[Finding],
    raise_findings: bool,
) -> RunVerdict:
    ref_info = run.unchanged_since
    if ref_info is None or not ref_info.uploads:
        return RunVerdict(run.run_id, run.status, NOT_VERIFIED, "unchanged without reference")
    earlier = by_id.get(ref_info.run_id)

    def earlier_size(ref: UploadRef) -> int | None:
        if earlier is not None:
            for up in earlier.uploads:
                if up.key == ref.key and up.bucket == ref.bucket and up.bytes is not None:
                    return up.bytes
        return ref.bytes if ref.bytes is not None else ref_info.bytes

    tiers: list[TierVerdict] = []
    overall, detail = VERIFIED, ""

    def bad(verdict: str, text: str, ref: UploadRef | None, kind: str) -> None:
        nonlocal overall, detail
        if raise_findings and kind:
            finder.append(
                Finding(kind, text, tier=ref.tier if ref else None, key=ref.key if ref else None)
            )
        if overall != TAMPER:
            overall, detail = verdict, text

    if earlier is None:
        # Reference run never reported: nothing to compare against, so no tamper finding.
        # Key and size from unchanged_since are still looked up for the per-tier detail.
        for ref in ref_info.uploads:
            tiers.append(TierVerdict(ref.tier, NOT_VERIFIED, "reference not previously reported"))
        return RunVerdict(
            run.run_id, run.status, NOT_VERIFIED, "reference not previously reported", tuple(tiers)
        )

    if earlier.content_hash != run.content_hash:
        bad(TAMPER, "unchanged since a run with a different content hash", None, KIND_INCONSISTENT)
    first = ref_info.uploads[0]
    recorded = earlier_size(first)
    if ref_info.bytes is not None and recorded is not None and ref_info.bytes != recorded:
        bad(TAMPER, "unchanged size disagrees with earlier report", None, KIND_INCONSISTENT)
    for ref in ref_info.uploads:
        v, d = _check_ref(ref, listings, earlier_size(ref))
        if v in ("hidden", "missing"):
            text = (
                "unchanged since a hidden object"
                if v == "hidden"
                else "unchanged since a missing object"
            )
            tiers.append(TierVerdict(ref.tier, TAMPER, d))
            bad(TAMPER, text, ref, KIND_INCONSISTENT)
        elif v == NOT_VERIFIED and d.startswith("size mismatch"):
            tiers.append(TierVerdict(ref.tier, TAMPER, d))
            bad(TAMPER, "unchanged since an object whose size changed", ref, KIND_INCONSISTENT)
        else:
            tiers.append(TierVerdict(ref.tier, v, d))
            if v == NOT_VERIFIED and overall == VERIFIED:
                overall, detail = NOT_VERIFIED, d
    return RunVerdict(run.run_id, run.status, overall, detail, tuple(tiers))


def key_upload_time(key: str) -> datetime | None:
    """The upload time encoded in the agent's object name, or None if it carries none."""
    match = _KEY_TIME_RE.search(key)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def is_lifecycle_hide(
    m: DeleteMarker, versions: tuple[ObjectVersion, ...], rule: LifecycleRule
) -> bool:
    """True when ``m`` is the provider's lifecycle rule hiding an object on schedule.

    The hidden version is the newest version of ``m.key`` modified at or before the
    marker. If the key has no version left at all (lifecycle deletes the hidden version
    a day after hiding), the time in the object key stands in for its upload time. A key
    with versions, but none before the marker, does not match.
    """
    same_key = [v for v in versions if v.key == m.key]
    before = [v for v in same_key if v.last_modified <= m.last_modified]
    uploaded_at: datetime | None
    if before:
        uploaded_at = max(before, key=lambda v: v.last_modified).last_modified
    elif same_key:
        return False
    else:
        uploaded_at = key_upload_time(m.key)
    if uploaded_at is None:
        return False
    age = m.last_modified - uploaded_at
    return rule.hide_after - LIFECYCLE_SKEW <= age <= rule.hide_after + rule.slack


def size_anomalies(listing: TierListing, factor: float | None) -> list[Finding]:
    """Size warnings for one tier listing (issue #15); ``factor`` None turns them off.

    Only the current version of each key counts, so hidden or superseded versions
    (lifecycle hides before deletion, #14) don't skew the window.
    """
    if factor is None:
        return []
    ordered = sorted((v for v in listing.versions if v.is_latest), key=lambda v: v.last_modified)
    if len(ordered) <= SIZE_ANOMALY_MIN_SAMPLES:
        return []
    newest = ordered[-1]
    history = [v.size for v in ordered[:-1]][-SIZE_ANOMALY_WINDOW:]
    detail = None
    peak = max(history)
    median = statistics.median(history)
    if peak > 0 and newest.size > factor * peak:
        detail = f"newest object {newest.size / peak:.1f}x the recent maximum size"
    elif median > 0 and newest.size < median / factor:
        detail = f"newest object {newest.size / median:.1f}x the recent median size"
    if detail is None:
        return []
    return [
        Finding(KIND_ANOMALY, detail, tier=listing.tier, key=newest.key, at=newest.last_modified)
    ]


def verify_job(inp: VerifyInput) -> VerifyResult:
    listings = {item.tier: item for item in inp.listings}
    by_id = {r.run_id: r for r in inp.runs}
    final = sorted(
        (r for r in inp.runs if r.status in ("uploaded", "unchanged", "failed")),
        key=lambda r: r.received_at,
    )
    claims = [r for r in final if r.status in ("uploaded", "unchanged")]
    latest_final = final[-1] if final else None
    latest_claim = claims[-1] if claims else None

    findings: list[Finding] = []
    warnings: list[Finding] = []
    verdicts: list[RunVerdict] = []
    for run in sorted(inp.runs, key=lambda r: r.received_at):
        if run.status == "uploaded":
            verdicts.append(_verify_uploaded(run, listings))
        elif run.status == "unchanged":
            verdicts.append(_verify_unchanged(run, by_id, listings, findings, run is latest_claim))
        else:
            verdicts.append(RunVerdict(run.run_id, run.status, NOT_APPLICABLE))
    verdict_by_id = {v.run_id: v for v in verdicts}

    listing_errors = tuple(f"{item.tier}: {item.error}" for item in inp.listings if item.error)

    # Findings from listings
    reported_keys: set[str] = set()
    for r in inp.runs:
        reported_keys.update(u.key for u in r.uploads)
        if r.unchanged_since:
            reported_keys.update(u.key for u in r.unchanged_since.uploads)
    window_start = min((r.received_at for r in inp.runs), default=None)
    lifecycle_markers: set[tuple[str, str]] = set()
    for item in inp.listings:
        if item.error:
            continue
        for m in item.markers:
            if item.lifecycle is not None and is_lifecycle_hide(m, item.versions, item.lifecycle):
                lifecycle_markers.add((item.tier, m.version_id))
                continue
            if m.version_id not in inp.known_marker_ids:
                findings.append(
                    Finding(
                        KIND_TAMPER, "hide marker", tier=item.tier, key=m.key, at=m.last_modified
                    )
                )
        if window_start is not None:
            for v in item.versions:
                if (
                    v.key not in reported_keys
                    and v.last_modified >= window_start
                    and inp.now - v.last_modified > inp.unreported_grace
                ):
                    findings.append(
                        Finding(
                            KIND_TAMPER,
                            "unreported object",
                            tier=item.tier,
                            key=v.key,
                            at=v.last_modified,
                        )
                    )
        warnings.extend(size_anomalies(item, inp.size_anomaly_factor))
    # A hidden object in the latest uploaded claim is already covered by a marker finding;
    # surface it too so the reason does not depend on marker acknowledgements.
    if latest_claim is not None:
        lv = verdict_by_id[latest_claim.run_id]
        if lv.verdict == TAMPER and latest_claim.status == "uploaded":
            findings.append(Finding(KIND_TAMPER, "object hidden", at=None))

    # Tier age check
    finest = finest_tier(inp.tiers)
    tier_ages: list[TierAge] = []
    for spec in inp.tiers:
        item = listings.get(spec.name)
        if item is None or item.error:
            continue
        current = [v for v in item.versions if v.is_latest]
        newest = max(current, key=lambda v: v.last_modified, default=None)
        limit = spec.upload_interval + inp.grace
        age = (inp.now - newest.last_modified) if newest else None
        exceeded = bool(claims) and (age is None or age > limit)
        tier_ages.append(
            TierAge(
                spec.name,
                newest.key if newest else None,
                newest.last_modified if newest else None,
                age,
                limit,
                exceeded,
            )
        )

    not_verified: list[str] = []
    stale: str | None = None
    if latest_claim is not None:
        lv = verdict_by_id[latest_claim.run_id]
        if lv.verdict == NOT_VERIFIED and not (listing_errors and lv.detail.startswith("listing ")):
            not_verified.append(lv.detail)
    if latest_claim is not None and latest_final is not None and latest_final.status != "failed":
        exceeded = [t for t in tier_ages if t.exceeded]
        # worst first: finest tier leads, then by age
        exceeded.sort(key=lambda t: (t.tier != finest, -(t.age.total_seconds() if t.age else 1e12)))
        for t in exceeded:
            if t.age is None:
                text = f"no object in {t.tier}"
            elif latest_claim.status == "unchanged":
                text = (
                    f"no upload for {fmt_age(t.age)}"
                    if t.tier == finest
                    else f"no upload to {t.tier} for {fmt_age(t.age)}"
                )
            else:
                text = (
                    f"newest object {fmt_age(t.age)} old"
                    if t.tier == finest
                    else f"newest {t.tier} object {fmt_age(t.age)} old"
                )
            if latest_claim.status == "unchanged" and t.age is not None:
                if stale is None:
                    stale = text
            else:
                not_verified.append(text)

    newest_verified: datetime | None = None
    ft = next((t for t in tier_ages if t.tier == finest), None)
    if ft is not None and ft.newest_key in reported_keys:
        newest_verified = ft.newest_at

    return VerifyResult(
        runs=tuple(verdicts),
        findings=tuple(findings),
        warnings=tuple(warnings),
        tier_ages=tuple(tier_ages),
        not_verified=tuple(dict.fromkeys(not_verified)),
        stale=stale,
        listing_errors=listing_errors,
        newest_verified_upload_at=newest_verified,
        latest_claim=verdict_by_id[latest_claim.run_id] if latest_claim else None,
        lifecycle_markers=frozenset(lifecycle_markers),
    )
