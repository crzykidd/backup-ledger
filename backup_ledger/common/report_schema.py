"""The report payload as the server accepts it (design §5.3).

Built to accept exactly what the agent's ``build_report`` sends. Unknown top-level and
nested fields are ignored rather than rejected: additive optional fields don't bump the
API revision (§3), so an older server must tolerate a newer agent's extras.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
)

from backup_ledger.common.units import parse_duration

# The range of ``api_revision`` values this code accepts (§3). The agent sends
# ``backup_ledger.common.report.API_REVISION``.
API_REVISION_MIN = 1
API_REVISION_MAX = 1

# Same rule as the agent's ``job`` field: the job name is the object key prefix.
JOB_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
JOB_SLUG_MAX = 64
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

RunStatus = Literal["running", "uploaded", "unchanged", "failed"]
FINAL_STATUSES = frozenset({"uploaded", "unchanged", "failed"})

Seconds = Annotated[int, BeforeValidator(parse_duration)]
ShortStr = Annotated[str, Field(max_length=255)]


def is_job_slug(value: str) -> bool:
    return bool(JOB_SLUG_RE.match(value)) and len(value) <= JOB_SLUG_MAX


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ReportedUpload(_Model):
    tier: ShortStr
    bucket: ShortStr
    object_key: Annotated[str, Field(max_length=1024)]
    etag: ShortStr | None = None
    bytes: Annotated[int, Field(ge=0)] | None = None


class ReportedBundle(_Model):
    bytes: Annotated[int, Field(ge=0)] | None = None
    uploads: list[ReportedUpload] = Field(default_factory=list, max_length=16)


class ReportedSource(_Model):
    name: ShortStr
    type: ShortStr
    status: Literal["ok", "warning", "failed"]
    bytes: Annotated[int, Field(ge=0)] | None = None
    files: Annotated[int, Field(ge=0)] | None = None


class UnchangedSince(_Model):
    run_id: ShortStr
    uploaded_at: AwareDatetime | None = None
    bytes: Annotated[int, Field(ge=0)] | None = None
    uploads: list[ReportedUpload] = Field(default_factory=list, max_length=16)


class UploadSettings(_Model):
    skip_unchanged: bool | None = None
    max_upload_age: Seconds | None = None


class Report(_Model):
    api_revision: int
    job: str
    run_id: str
    status: RunStatus
    host: ShortStr | None = None
    agent_version: Annotated[str, Field(max_length=64)] | None = None
    recipe: ShortStr | None = None
    started_at: AwareDatetime
    ended_at: AwareDatetime | None = None
    schedule: ShortStr | None = None
    timezone: Annotated[str, Field(max_length=64)] | None = None
    next_run_at: AwareDatetime | None = None
    tiers: list[ShortStr] = Field(default_factory=list, max_length=8)
    upload: UploadSettings | None = None
    # The agent sends a count of ticks skipped since the previous report; §5.3 once
    # showed a list of tick times, which is still accepted (and counted).
    overlaps: Annotated[int, Field(ge=0)] | list[AwareDatetime] = 0
    content_hash: Annotated[str, Field(max_length=128)] | None = None
    sources: list[ReportedSource] = Field(default_factory=list, max_length=256)
    bundle: ReportedBundle | None = None
    unchanged_since: UnchangedSince | None = None
    # The agent caps at 2 KiB; the server re-redacts and re-caps on receipt.
    error: Annotated[str, Field(max_length=16384)] | None = None

    @field_validator("job")
    @classmethod
    def _job(cls, value: str) -> str:
        if not is_job_slug(value):
            raise ValueError("job names use lowercase letters, digits and '-' (up to 64)")
        return value

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not _RUN_ID_RE.match(value):
            raise ValueError("run_id: letters, digits, '.', '_' and '-' only (up to 128)")
        return value

    @property
    def is_final(self) -> bool:
        return self.status in FINAL_STATUSES

    @property
    def overlap_count(self) -> int:
        return self.overlaps if isinstance(self.overlaps, int) else len(self.overlaps)

    @property
    def overlap_ticks(self) -> list[datetime]:
        return [] if isinstance(self.overlaps, int) else list(self.overlaps)
