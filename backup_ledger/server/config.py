"""Server settings: environment plus the optional ``server.yml`` (design §6.1).

Secrets never live in ``server.yml`` or the database: ``*_env`` fields hold env var
*names*. Report-token hashes live in the database (minted in the UI or CLI), not here.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from backup_ledger.common.config import Duration, EnvName
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import (
    find_identity_in_env,
    find_identity_in_text,
    format_validation_error,
)
from backup_ledger.common.report_schema import is_job_slug
from backup_ledger.common.schedule import validate_cron
from backup_ledger.common.units import format_duration

log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "/data"
DEFAULT_SERVER_CONFIG = "/config/server.yml"
DB_FILENAME = "backup-ledger.db"
SETUP_TOKEN_FILENAME = "setup-token"  # noqa: S105 - a file name
TIER_NAMES = ("frequent", "daily", "weekly", "long")
DAY_S = 86400


def _anomaly_factor(value: object) -> object:
    """``off`` (YAML also reads an unquoted off as false) disables; else a number > 1."""
    if value is False or (isinstance(value, str) and value.strip().lower() == "off"):
        return False
    if value is True or not isinstance(value, int | float):
        raise ValueError("expected a number above 1, or off")
    if value <= 1:  # checked here: 0 would otherwise match False
        raise ValueError("must be above 1 (use off to turn the check off)")
    return float(value)


# a size-anomaly factor: a number above 1, or ``off`` (stored as False)
AnomalyFactor = Annotated[float | Literal[False], BeforeValidator(_anomaly_factor)]


def _lifecycle_age(value: int | None) -> int | None:
    if value is not None and value < DAY_S:
        raise ValueError("provider lifecycle rules count whole days: use 1d or more")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BucketConfig(_Model):
    name: str
    endpoint: str
    region: str | None = None
    key_id_env: EnvName
    key_env: EnvName
    # The bucket's lifecycle "hide after" age (B2 daysFromUploadingToHiding, S3
    # Expiration days). Unset: every hide/delete marker is a tamper finding (design §6.3).
    lifecycle_hide_after: Duration | None = None
    lifecycle_slack: Duration = 2 * DAY_S  # how late a lifecycle hide may land

    @field_validator("lifecycle_hide_after")
    @classmethod
    def _hide_after(cls, value: int | None) -> int | None:
        return _lifecycle_age(value)


class DefaultsConfig(_Model):
    max_upload_age_limit: Duration = 48 * 3600
    overlap_alert_after: int = Field(3, ge=1)
    verify_interval: Duration = 3600
    realert_interval: Duration = 24 * 3600
    # size warning (design §6.3): newest object > factor x the largest of the previous
    # 10, or < 1/factor of their median; off turns the check off
    size_anomaly_factor: AnomalyFactor = 3.0


class HistoryConfig(_Model):
    unchanged_days: int = Field(90, ge=1)
    keep_days: int = Field(730, ge=1)


class JobOverride(_Model):
    grace: Duration | None = None
    schedule_override: str | None = None
    enabled: bool | None = None
    # per-tier lifecycle hide age for this job's prefix, for a per-prefix rule in a
    # shared bucket; overrides the bucket's lifecycle_hide_after (design §8)
    lifecycle_hide_after: dict[str, Duration] = Field(default_factory=dict)
    # this job's size-warning factor, or off; unset: defaults.size_anomaly_factor
    size_anomaly_factor: AnomalyFactor | None = None

    @field_validator("lifecycle_hide_after")
    @classmethod
    def _lifecycle(cls, value: dict[str, int]) -> dict[str, int]:
        bad = sorted(t for t in value if t not in TIER_NAMES)
        if bad:
            known = ", ".join(TIER_NAMES)
            raise ValueError(f"unknown tier(s): {', '.join(bad)} (expected {known})")
        for age in value.values():
            _lifecycle_age(age)
        return value

    @field_validator("schedule_override")
    @classmethod
    def _cron(cls, value: str | None) -> str | None:
        if value is not None:
            validate_cron(value)
        return value


class NtfyAlert(_Model):
    type: Literal["ntfy"]
    url: str
    token_env: EnvName | None = None


class WebhookAlert(_Model):
    type: Literal["webhook"]
    url: str
    secret_env: EnvName | None = None


Alert = Annotated[NtfyAlert | WebhookAlert, Field(discriminator="type")]


class HealthConfig(_Model):
    token_env: EnvName = "BL_HEALTH_TOKEN"  # noqa: S105 - an env var name


class ServerConfig(_Model):
    buckets: list[BucketConfig] = Field(default_factory=list)
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    history: HistoryConfig = Field(default_factory=HistoryConfig)
    jobs: dict[str, JobOverride] = Field(default_factory=dict)
    alerts: list[Alert] = Field(default_factory=list)
    health: HealthConfig = Field(default_factory=HealthConfig)

    @field_validator("jobs")
    @classmethod
    def _job_names(cls, value: dict[str, JobOverride]) -> dict[str, JobOverride]:
        bad = sorted(name for name in value if not is_job_slug(name))
        if bad:
            raise ValueError(f"invalid job name(s): {', '.join(bad)}")
        return value

    def warnings(self) -> list[str]:
        """Settings that load but are probably wrong (logged on start, not fatal)."""
        out: list[str] = []
        cap = self.defaults.max_upload_age_limit
        ages = [(f"buckets[{b.name}]", b.lifecycle_hide_after) for b in self.buckets]
        ages += [
            (f"jobs.{job}.lifecycle_hide_after.{tier}", age)
            for job, o in self.jobs.items()
            for tier, age in o.lifecycle_hide_after.items()
        ]
        for where, age in ages:
            if age is not None and age <= cap:
                out.append(
                    f"{where}: lifecycle_hide_after ({format_duration(age)}) is not above "
                    f"defaults.max_upload_age_limit ({format_duration(cap)}); the object an "
                    "unchanged run points at may be hidden before it is replaced (design §8)"
                )
        return out

    def size_anomaly_factor_for(self, job: str) -> float | None:
        """The job's effective size-warning factor, or None when the check is off."""
        override = self.jobs.get(job)
        value = (
            override.size_anomaly_factor
            if override is not None and override.size_anomaly_factor is not None
            else self.defaults.size_anomaly_factor
        )
        return None if value is False else float(value)

    def lifecycle_for(self, job: str, tier: str, bucket: str) -> tuple[int, int] | None:
        """``(hide_after, slack)`` seconds for a job's tier prefix, or None if not set."""
        cfg = next((b for b in self.buckets if b.name == bucket), None)
        override = self.jobs.get(job)
        age = override.lifecycle_hide_after.get(tier) if override else None
        if age is None and cfg is not None:
            age = cfg.lifecycle_hide_after
        if age is None:
            return None
        return age, cfg.lifecycle_slack if cfg is not None else 2 * DAY_S


def _guard_secrets(text: str, source: str, environ: Mapping[str, str]) -> None:
    errors = [
        f"{source} line {n}: contains an age identity (private key); it must never be "
        "configured on the server"
        for n in find_identity_in_text(text)
    ]
    errors += [
        f"environment variable {name} contains an age identity (private key); it must "
        "never be present on the server"
        for name in find_identity_in_env(environ)
    ]
    if errors:
        raise ConfigError(errors)


def parse_server_config(text: str, source: str = "server.yml") -> ServerConfig:
    try:
        raw: Any = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise ConfigError([f"{source}: not valid YAML ({exc.__class__.__name__})"]) from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError([f"{source}: the top level must be a mapping"])
    jobs = raw.get("jobs")
    if isinstance(jobs, dict):
        moved = sorted(
            name for name, job in jobs.items() if isinstance(job, dict) and "token_sha256" in job
        )
        if moved:
            raise ConfigError(
                [
                    f"jobs.{name}.token_sha256: report tokens now live in the server "
                    "database; remove this line and mint one with "
                    f"`backup-ledger-server token new --job {name}` or in the UI"
                    for name in moved
                ]
            )
    try:
        return ServerConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc, raw)) from None


def _parse_proxies(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks = []
    for part in value.replace(",", " ").split():
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise ConfigError(
                [f"BL_TRUSTED_PROXIES: {part!r} is not an IP address or CIDR network"]
            ) from None
    return networks


def _parse_base_url(value: str | None) -> str | None:
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query:
        raise ConfigError(["BL_BASE_URL: expected an absolute URL such as https://example.com"])
    return value.rstrip("/")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Argon2Params:
    """Explicit Argon2id parameters (RFC 9106 second recommendation, 64 MiB)."""

    time_cost: int = 3
    memory_cost: int = 65536  # KiB
    parallelism: int = 4
    hash_len: int = 32
    salt_len: int = 16


@dataclass
class Settings:
    data_dir: Path
    config_path: Path | None
    config: ServerConfig
    trusted_proxies: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = field(
        default_factory=list
    )
    base_url: str | None = None
    insecure_cookies: bool = False
    admin_user: str | None = None
    admin_password_file: Path | None = None
    environ: Mapping[str, str] = field(default_factory=dict)
    argon2: Argon2Params = field(default_factory=Argon2Params)
    database_url: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILENAME

    @property
    def db_url(self) -> str:
        return self.database_url or f"sqlite:///{self.db_path}"

    @property
    def setup_token_path(self) -> Path:
        return self.data_dir / SETUP_TOKEN_FILENAME

    @property
    def base_origin(self) -> str | None:
        if not self.base_url:
            return None
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}".lower()

    @property
    def health_token(self) -> str | None:
        return self.environ.get(self.config.health.token_env) or None

    def secret_values(self) -> list[str]:
        """Every secret this server holds in env (list keys, alert secrets, health token).

        For redacting error text before it is stored or shown. Values shorter than 4
        characters are ignored (they would mangle ordinary text).
        """
        names = [b.key_env for b in self.config.buckets]
        names += [b.key_id_env for b in self.config.buckets]
        names.append(self.config.health.token_env)
        for alert in self.config.alerts:
            names.append(alert.token_env if isinstance(alert, NtfyAlert) else alert.secret_env)  # type: ignore[arg-type]
        values = {self.environ.get(n, "") for n in names if n}
        return sorted((v for v in values if len(v) >= 4), key=len, reverse=True)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = dict(os.environ if environ is None else environ)
        errors: list[str] = []
        data_dir = Path(env.get("BL_DATA_DIR") or DEFAULT_DATA_DIR)
        explicit = env.get("BL_SERVER_CONFIG")
        config_path = Path(explicit or DEFAULT_SERVER_CONFIG)
        config = ServerConfig()
        text = ""
        if config_path.exists():
            try:
                text = config_path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"{config_path}: cannot read ({exc.strerror})")
        elif explicit:
            errors.append(f"BL_SERVER_CONFIG: {config_path} does not exist")
        else:
            config_path = None  # type: ignore[assignment]
        try:
            _guard_secrets(text, str(config_path or "server.yml"), env)
        except ConfigError as exc:
            errors += exc.errors
        if not errors and text:
            try:
                config = parse_server_config(text, str(config_path))
            except ConfigError as exc:
                errors += exc.errors
        try:
            proxies = _parse_proxies(env.get("BL_TRUSTED_PROXIES", ""))
        except ConfigError as exc:
            errors += exc.errors
            proxies = []
        try:
            base_url = _parse_base_url(env.get("BL_BASE_URL"))
        except ConfigError as exc:
            errors += exc.errors
            base_url = None
        password_file = env.get("BL_ADMIN_PASSWORD_FILE")
        if env.get("BL_ADMIN_PASSWORD"):
            errors.append(
                "BL_ADMIN_PASSWORD is not supported: put the password in a file and set "
                "BL_ADMIN_PASSWORD_FILE to its path"
            )
        if errors:
            raise ConfigError(errors)
        for warning in config.warnings():
            log.warning("%s", warning)
        return cls(
            data_dir=data_dir,
            config_path=config_path,
            config=config,
            trusted_proxies=proxies,
            base_url=base_url,
            insecure_cookies=_truthy(env.get("BL_INSECURE_COOKIES")),
            admin_user=env.get("BL_ADMIN_USER") or None,
            admin_password_file=Path(password_file) if password_file else None,
            environ=env,
        )
