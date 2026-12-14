"""Health endpoint text (design §6.5). Plain text, stable wording for monitors."""

from __future__ import annotations

from collections.abc import Mapping

from .status import AWAITING, JobStatus


def job_health(status: JobStatus) -> tuple[int, str]:
    """``200 ok`` (or ``200 awaiting first report``), otherwise ``503 <reason>``."""
    if status.healthy:
        return 200, "awaiting first report" if status.state == AWAITING else "ok"
    return 503, status.reason


def overall_health(statuses: Mapping[str, JobStatus]) -> tuple[int, str]:
    """``200 ok`` when every enabled job is healthy, else 503 with ``<job>: <reason>`` lines."""
    failing = [
        f"{name}: {st.reason}"
        for name, st in sorted(statuses.items())
        if st.state != "disabled" and not st.healthy
    ]
    if failing:
        return 503, "\n".join(failing)
    return 200, "ok"
