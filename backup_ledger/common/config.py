"""Agent config schema (design §4.2, §4.6, §4.9, §4.10).

These models describe the whole agent config, including fields that later build parts
implement. Secrets never appear here: ``*_env`` fields hold the *name* of an environment
variable, and the loader refuses anything that looks like a value.
"""

import re
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
    model_validator,
)

from backup_ledger.common.schedule import tick_gaps, validate_cron
from backup_ledger.common.units import format_duration, format_size, parse_duration, parse_size

MAX_JITTER_DEFAULT_S = 600
DEFAULT_MAX_UPLOAD_AGE_S = 24 * 3600

Duration = Annotated[
    int,
    BeforeValidator(parse_duration),
    PlainSerializer(format_duration, return_type=str, when_used="json"),
]
Size = Annotated[
    int,
    BeforeValidator(parse_size),
    PlainSerializer(format_size, return_type=str, when_used="json"),
]

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SOURCE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_AGE_RECIPIENT_RE = re.compile(r"^age1[a-z0-9]{10,}$")
_SSH_RECIPIENT_RE = re.compile(r"^(ssh-ed25519|ssh-rsa) [A-Za-z0-9+/=]+( \S.*)?$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

# The agent sets these itself for `command` sources (§4.2.3).
RESERVED_COMMAND_ENV = frozenset({"BL_OUTPUT_DIR", "BL_JOB", "BL_RUN_ID"})


def _check_env_name(value: str) -> str:
    """An env var *name*; anything that looks like a secret value is rejected."""
    looks_secret = any(c in value for c in "/+=") or len(value) > 64
    if looks_secret or not _ENV_NAME_RE.match(value):
        raise ValueError(
            "this field takes the *name* of an environment variable "
            "(such as BL_DAILY_KEY), not its value"
        )
    return value


EnvName = Annotated[str, BeforeValidator(lambda v: _check_env_name(v) if isinstance(v, str) else v)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- sources (§4.2.1) ---------------------------------------------------------------


class _SourceBase(_Model):
    name: str
    optional: bool = False

    @field_validator("name")
    @classmethod
    def _name_is_dirname(cls, value: str) -> str:
        if not _SOURCE_NAME_RE.match(value):
            raise ValueError(
                "source names use lowercase letters, digits, '-' and '_' "
                "(the name becomes a directory in the bundle)"
            )
        return value


class PostgresSource(_SourceBase):
    type: Literal["postgres"]
    host: str
    port: int = Field(5432, ge=1, le=65535)
    database: str
    user: str
    password_env: EnvName
    pg_major: int
    format: Literal["plain", "custom"] = "plain"
    extra_args: list[str] = []

    @field_validator("pg_major")
    @classmethod
    def _pg_major_shipped(cls, value: int) -> int:
        if value not in (15, 16, 17):
            raise ValueError("the image ships pg_dump majors 15, 16 and 17")
        return value


class MysqlSource(_SourceBase):
    type: Literal["mysql"]
    host: str
    port: int = Field(3306, ge=1, le=65535)
    database: str
    user: str
    password_env: EnvName
    flavor: Literal["mysql", "mariadb"] = "mysql"
    extra_args: list[str] = []


class SqliteSource(_SourceBase):
    type: Literal["sqlite"]
    path: str
    busy_timeout: Duration = 5


class FilesSource(_SourceBase):
    type: Literal["files"]
    path: str
    # Globs (see agent/sources/files.py). ``extra_exclude`` is folded into ``exclude`` at
    # load time, so a job can add to a recipe's list without restating it; ``config show``
    # prints the merged list in ``exclude``.
    exclude: list[str] = []
    extra_exclude: list[str] = []
    # Globs for paths that may be unreadable: skipped with a warning. Any other unreadable
    # path fails the run.
    allow_unreadable: list[str] = []
    one_file_system: bool = True
    follow_symlinks: bool = False

    @model_validator(mode="after")
    def _fold_extra_exclude(self) -> Self:
        if self.extra_exclude:
            merged = list(self.exclude)
            merged += [p for p in self.extra_exclude if p not in merged]
            self.exclude = merged
            self.extra_exclude = []
        return self


class DirSource(_SourceBase):
    type: Literal["dir"]
    path: str
    include: str = "*"
    select: Literal["newest", "new_since_last"] = "newest"
    min_age: Duration = 120
    # ``select_type: dir`` makes the units immediate subdirectories of ``path`` (a whole
    # folder is shipped under ``sources/<name>/<folder>/``) instead of files.
    select_type: Literal["file", "dir"] = "file"
    # Folder mode only: a folder counts once this file exists in it; ``min_age`` then
    # applies to the marker's mtime.
    complete_marker: str | None = None
    # Fail the source when no eligible candidate is newer than this (the app's own backup
    # has not run). Unset: no limit.
    max_age: Duration | None = None

    @model_validator(mode="after")
    def _marker_needs_dir_mode(self) -> Self:
        if self.complete_marker is not None:
            if self.select_type != "dir":
                raise ValueError("complete_marker needs select_type: dir")
            if not self.complete_marker or "/" in self.complete_marker:
                raise ValueError("complete_marker must be a file name, not a path")
        return self


class CommandSource(_SourceBase):
    type: Literal["command"]
    run: str
    timeout: Duration = 1800
    env: list[EnvName] = []
    restore_notes: str | None = None

    @field_validator("env")
    @classmethod
    def _env_not_reserved(cls, value: list[str]) -> list[str]:
        for name in value:
            if name in RESERVED_COMMAND_ENV:
                raise ValueError(f"{name} is set by the agent; remove it from env")
        return value


Source = Annotated[
    PostgresSource | MysqlSource | SqliteSource | FilesSource | DirSource | CommandSource,
    Field(discriminator="type"),
]


# --- the rest of the config ---------------------------------------------------------


class UploadConfig(_Model):
    skip_unchanged: bool = True
    max_upload_age: Duration = DEFAULT_MAX_UPLOAD_AGE_S


class EncryptionConfig(_Model):
    recipients: list[str] = []
    recipients_file: str | None = None

    @field_validator("recipients")
    @classmethod
    def _public_keys_only(cls, value: list[str]) -> list[str]:
        for item in value:
            if not (_AGE_RECIPIENT_RE.match(item) or _SSH_RECIPIENT_RE.match(item)):
                raise ValueError(
                    "recipients must be age public keys (age1...) or SSH public keys "
                    "(ssh-ed25519 ... / ssh-rsa ...)"
                )
        return value

    @model_validator(mode="after")
    def _at_least_one(self) -> "EncryptionConfig":
        if not self.recipients and not self.recipients_file:
            raise ValueError("set recipients or recipients_file; a bundle needs a recipient")
        return self


class TierConfig(_Model):
    bucket: str
    key_id_env: EnvName
    key_env: EnvName

    @field_validator("bucket")
    @classmethod
    def _bucket_name(cls, value: str) -> str:
        if not _BUCKET_RE.match(value):
            raise ValueError("bucket names are 3-63 lowercase letters, digits, '.' and '-'")
        return value


class TiersConfig(_Model):
    frequent: TierConfig | None = None
    daily: TierConfig
    weekly: TierConfig
    long: TierConfig | None = None

    def configured(self) -> dict[str, TierConfig]:
        """Configured tiers, finest first."""
        pairs = (
            ("frequent", self.frequent),
            ("daily", self.daily),
            ("weekly", self.weekly),
            ("long", self.long),
        )
        return {name: tier for name, tier in pairs if tier is not None}

    @model_validator(mode="after")
    def _one_bucket_per_tier(self) -> "TiersConfig":
        seen: dict[str, str] = {}
        for name, tier in self.configured().items():
            if tier.bucket in seen:
                raise ValueError(
                    f"tiers {seen[tier.bucket]} and {name} use the same bucket; "
                    "each tier needs its own bucket (default object lock is per bucket)"
                )
            seen[tier.bucket] = name
        return self


class DestinationConfig(_Model):
    endpoint: str
    region: str
    tiers: TiersConfig
    multipart_part_size: Size = 64 * 1024**2
    # `md5` is the safe default for object-locked buckets; `sdk-default` leaves the SDK's
    # own checksum behaviour alone. Prototype check #1 decides per provider.
    checksum: Literal["md5", "sdk-default"] = "md5"

    @field_validator("endpoint")
    @classmethod
    def _endpoint_url(cls, value: str) -> str:
        if not re.match(r"^https?://[^/\s]+", value):
            raise ValueError("expected an http:// or https:// URL")
        return value

    @field_validator("multipart_part_size")
    @classmethod
    def _part_size_floor(cls, value: int) -> int:
        if value < 5 * 1024**2:
            raise ValueError("S3 multipart parts must be at least 5MiB")
        return value


class LocalConfig(_Model):
    path: str = "/state/bundles"
    keep: int = Field(3, ge=0)


class ReportConfig(_Model):
    url: str
    token_env: EnvName
    timeout: Duration = 10

    @field_validator("url")
    @classmethod
    def _url_scheme(cls, value: str) -> str:
        if not re.match(r"^https?://[^/\s]+", value):
            raise ValueError("expected an http:// or https:// URL")
        return value


class HealthConfig(_Model):
    port: int = Field(8080, ge=1, le=65535)
    max_age: Literal["auto"] | Duration = "auto"


class LogConfig(_Model):
    level: Literal["debug", "info", "warning", "error"] = "info"


class AgentConfig(_Model):
    job: str
    schedule: str | None = None
    jitter: Duration | None = None
    recipe: str | None = None
    recipe_restore_notes: str | None = None
    upload: UploadConfig = Field(default_factory=UploadConfig)
    sources: list[Source] = Field(min_length=1)
    encryption: EncryptionConfig
    destination: DestinationConfig
    local: LocalConfig = Field(default_factory=LocalConfig)
    report: ReportConfig | None = None
    health: HealthConfig = Field(default_factory=HealthConfig)
    log: LogConfig = Field(default_factory=LogConfig)

    # Notes produced while validating (auto-raised values, http report URL, ...).
    _warnings: list[str] = []

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    @field_validator("job")
    @classmethod
    def _job_slug(cls, value: str) -> str:
        if not _SLUG_RE.match(value) or len(value) > 64:
            raise ValueError(
                "job names use lowercase letters, digits and '-' (up to 64); "
                "the name becomes the object key prefix"
            )
        return value

    @field_validator("schedule")
    @classmethod
    def _cron(cls, value: str | None) -> str | None:
        if value is not None:
            validate_cron(value)
        return value

    @model_validator(mode="after")
    def _cross_checks(self) -> "AgentConfig":
        self._warnings = []

        names = [s.name for s in self.sources]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"sources: duplicate source name(s): {', '.join(duplicates)}")

        credential_envs = self.credential_env_names()
        for source in self.sources:
            if isinstance(source, CommandSource):
                leaked = sorted(set(source.env) & credential_envs)
                if leaked:
                    raise ValueError(
                        f"sources.{source.name}.env lists the agent's own credential "
                        f"variable(s) {', '.join(leaked)}; a command script never gets "
                        "storage keys or the report token"
                    )

        if self.schedule is not None:
            shortest, longest = tick_gaps(self.schedule)
            if self.jitter is None:
                self.jitter = min(MAX_JITTER_DEFAULT_S, shortest // 10)
            elif self.jitter >= shortest:
                raise ValueError(
                    f"jitter ({format_duration(self.jitter)}) must be shorter than the "
                    f"schedule interval ({format_duration(shortest)})"
                )
            if self.upload.max_upload_age < longest:
                self._warnings.append(
                    f"upload.max_upload_age {format_duration(self.upload.max_upload_age)} "
                    f"is shorter than the longest gap between ticks "
                    f"({format_duration(longest)}); raised to {format_duration(longest)}"
                )
                self.upload.max_upload_age = longest

        if self.report is not None and self.report.url.startswith("http://"):
            self._warnings.append(
                "report.url is not https://; fine on a trusted LAN, otherwise use TLS"
            )
        return self

    def credential_env_names(self) -> set[str]:
        """Env var names this agent uses for its own credentials."""
        names: set[str] = set()
        for tier in self.destination.tiers.configured().values():
            names.update((tier.key_id_env, tier.key_env))
        if self.report is not None:
            names.add(self.report.token_env)
        return names
