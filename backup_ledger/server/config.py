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
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from backup_ledger.common.config import Duration, EnvName
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.loader import (
    find_identity_in_env,
    find_identity_in_text,
    format_validation_error,
)
from backup_ledger.common.report_schema import is_job_slug
from backup_ledger.common.schedule import validate_cron

log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = "/data"
DEFAULT_SERVER_CONFIG = "/config/server.yml"
DB_FILENAME = "backup-ledger.db"
SETUP_TOKEN_FILENAME = "setup-token"  # noqa: S105 - a file name


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BucketConfig(_Model):
    name: str
    endpoint: str
    region: str | None = None
    key_id_env: EnvName
    key_env: EnvName


class DefaultsConfig(_Model):
    max_upload_age_limit: Duration = 48 * 3600
    overlap_alert_after: int = Field(3, ge=1)
    verify_interval: Duration = 3600
    realert_interval: Duration = 24 * 3600


class HistoryConfig(_Model):
    unchanged_days: int = Field(90, ge=1)
    keep_days: int = Field(730, ge=1)


class JobOverride(_Model):
    grace: Duration | None = None
    schedule_override: str | None = None
    enabled: bool | None = None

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
