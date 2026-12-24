"""The job status badge (design §6.3).

Status values (the one place they are defined)::

  | Status       | Kind            | Meaning                                  | Healthy?           |
  | running      | run, reported   | the agent started a run (best-effort)    | -                  |
  | uploaded     | run, reported   | a new object; verified once the listing  | yes, once verified |
  |              |                 | shows it                                 |                    |
  | unchanged    | run, reported   | nothing changed, no tier due; verified   | yes, once verified |
  |              |                 | against the object it points to          |                    |
  | failed       | run, reported   | the agent reported failure, with reason  | no                 |
  | overlap      | event, reported | a tick was not started, previous run     | no after N in a row|
  |              |                 | still going                              |                    |
  | missed       | job, derived    | no final report by next_run_at + grace   | no                 |
  | not verified | job, derived    | reported, but the listing disagrees      | no                 |
  |              |                 | (missing, hidden, wrong size, or the     |                    |
  |              |                 | bucket-only age check fails)             |                    |
  | stale        | job, derived    | reports keep arriving (typically         | no                 |
  |              |                 | unchanged) but the newest verified       |                    |
  |              |                 | upload is older than the effective       |                    |
  |              |                 | max_upload_age + schedule interval+grace |                    |

A job's badge shows the worst current state; precedence::

    inconsistency/tamper > not verified > stale > missed > failed > overlaps > ok

Additions made here, both documented in the build report: ``verification_failing`` (the
listing itself failed) ranks with ``not verified``, just after it; ``revision`` (agent
revision outside the accepted range) ranks between ``failed`` and overlaps. ``awaiting``
(no report yet) and ``disabled`` are healthy and never alert.

Warnings (size anomalies, issue #15) sit below the whole chain and never set the badge:
with nothing else wrong the state stays ``ok`` (health 200) and a ``warning`` condition
rides along in ``conditions``, so it alerts (once, at low priority) and the pages can
mark the job. With a real problem the problem wins and the warning is still listed.

``job_status`` returns the top state, and ``conditions``: every active condition in
precedence order, which the alert state machine keys on (one alert state per kind).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .schedule import ScheduleResult
from .verify import VerifyResult

# alert / condition kinds, in precedence order
TAMPER = "tamper"
NOT_VERIFIED = "not_verified"
VERIFICATION_FAILING = "verification_failing"
STALE = "stale"
MISSED = "missed"
FAILED = "failed"
REVISION = "revision"
OVERLAP = "overlap"
WARNING = "warning"  # never a state: listed in conditions only, after PRECEDENCE
OK = "ok"
AWAITING = "awaiting"
DISABLED = "disabled"

PRECEDENCE = (TAMPER, NOT_VERIFIED, VERIFICATION_FAILING, STALE, MISSED, FAILED, REVISION, OVERLAP)
HEALTHY_STATES = (OK, AWAITING, DISABLED)

MAX_ERROR_CHARS = 200


@dataclass(frozen=True)
class RunInfo:
    """The latest final (non-``running``) report."""

    status: str  # uploaded | unchanged | failed
    at: datetime
    error: str | None = None


@dataclass(frozen=True)
class Condition:
    kind: str
    reason: str
    since: datetime | None = None


@dataclass(frozen=True)
class JobStatus:
    state: str
    reason: str
    since: datetime | None = None
    conditions: tuple[Condition, ...] = ()

    @property
    def healthy(self) -> bool:
        return self.state in HEALTHY_STATES

    @property
    def warning(self) -> Condition | None:
        return next((c for c in self.conditions if c.kind == WARNING), None)


def _one_line(text: str | None) -> str:
    flat = " ".join((text or "").split())
    if len(flat) > MAX_ERROR_CHARS:
        flat = flat[: MAX_ERROR_CHARS - 3] + "..."
    return flat or "no error given"


def _more(first: str, total: int) -> str:
    return first if total <= 1 else f"{first} (+{total - 1} more)"


def job_status(
    *,
    now: datetime,
    latest_run: RunInfo | None,
    verify: VerifyResult | None,
    schedule: ScheduleResult | None,
    enabled: bool = True,
    revision_problem: str | None = None,
) -> JobStatus:
    if not enabled:
        return JobStatus(DISABLED, "disabled")

    found: dict[str, Condition] = {}
    warning: Condition | None = None
    if verify is not None:
        tamper = verify.tamper_findings
        if tamper:
            stamps = [f.at for f in tamper if f.at]
            found[TAMPER] = Condition(
                TAMPER, _more(tamper[0].reason, len(tamper)), min(stamps) if stamps else now
            )
        if verify.not_verified:
            found[NOT_VERIFIED] = Condition(
                NOT_VERIFIED,
                _more(f"not verified: {verify.not_verified[0]}", len(verify.not_verified)),
                latest_run.at if latest_run else now,
            )
        if verify.listing_errors:
            found[VERIFICATION_FAILING] = Condition(
                VERIFICATION_FAILING,
                _more(
                    f"verification failing: {verify.listing_errors[0]}", len(verify.listing_errors)
                ),
                now,
            )
        if verify.warnings:
            stamps = [f.at for f in verify.warnings if f.at]
            warning = Condition(
                WARNING,
                _more(verify.warnings[0].reason, len(verify.warnings)),
                min(stamps) if stamps else now,
            )
        if verify.stale:
            found[STALE] = Condition(
                STALE, f"stale: {verify.stale}", verify.newest_verified_upload_at or now
            )
    if schedule is not None and schedule.missed:
        found[MISSED] = Condition(
            MISSED, f"missed run (due {schedule.due_clock})", schedule.missed_since
        )
    if latest_run is not None and latest_run.status == "failed":
        found[FAILED] = Condition(
            FAILED, f"last run failed: {_one_line(latest_run.error)}", latest_run.at
        )
    if revision_problem:
        found[REVISION] = Condition(
            REVISION, f"agent revision out of range: {revision_problem}", now
        )
    if schedule is not None and schedule.overlap_alert:
        found[OVERLAP] = Condition(
            OVERLAP,
            f"{schedule.consecutive_overlaps} overlaps in a row",
            latest_run.at if latest_run else now,
        )

    ordered = tuple(found[k] for k in PRECEDENCE if k in found)
    extra = (warning,) if warning is not None else ()
    if ordered:
        top = ordered[0]
        return JobStatus(top.kind, top.reason, top.since, ordered + extra)
    if latest_run is None:
        return JobStatus(AWAITING, "awaiting first report", conditions=extra)
    return JobStatus(OK, "ok", latest_run.at, extra)
