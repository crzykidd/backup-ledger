"""Load, guard, expand and validate an agent config.

Order: read file -> refuse age identities -> parse YAML -> apply ``BL_`` env overrides ->
expand the recipe -> validate with the same models as a hand-written config.
"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from backup_ledger.common.config import AgentConfig
from backup_ledger.common.errors import ConfigError
from backup_ledger.common.recipes import expand_recipe

DEFAULT_CONFIG_PATH = "/config/agent.yml"
# Built from two parts so this source file isn't itself flagged by secret scanners.
AGE_IDENTITY_MARKER = "AGE-SECRET" + "-KEY-"

# Top-level scalars: BL_<NAME> overrides <name>.
_TOP_LEVEL_OVERRIDES = {
    "BL_JOB": ("job",),
    "BL_SCHEDULE": ("schedule",),
    "BL_JITTER": ("jitter",),
    "BL_RECIPE": ("recipe",),
}
# Short aliases for common nested scalars.
_ALIAS_OVERRIDES = {
    "BL_LOG_LEVEL": ("log", "level"),
    "BL_REPORT_URL": ("report", "url"),
    "BL_HEALTH_PORT": ("health", "port"),
}
# Structured fields that are YAML-only.
_YAML_ONLY = {"sources", "params", "overrides"}


def config_path_from_env(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get("BL_CONFIG") or DEFAULT_CONFIG_PATH


def find_identity_in_text(text: str) -> list[int]:
    """Line numbers (1-based) containing an age identity. Never returns the content."""
    return [n for n, line in enumerate(text.splitlines(), start=1) if AGE_IDENTITY_MARKER in line]


def find_identity_in_env(environ: Mapping[str, str]) -> list[str]:
    """Names of env vars whose value contains an age identity. Never returns values."""
    return sorted(name for name, value in environ.items() if AGE_IDENTITY_MARKER in value)


def _guard_identity(text: str, source: str, environ: Mapping[str, str]) -> None:
    errors: list[str] = []
    for line in find_identity_in_text(text):
        errors.append(
            f"{source} line {line}: contains an age identity (private key); the identity "
            "must never be configured where the agent runs, only public recipients"
        )
    for name in find_identity_in_env(environ):
        errors.append(
            f"environment variable {name} contains an age identity (private key); the "
            "identity must never be present where the agent runs"
        )
    if errors:
        raise ConfigError(errors)


def apply_env_overrides(
    raw: dict[str, Any], environ: Mapping[str, str]
) -> tuple[dict[str, Any], dict[tuple[str, ...], str]]:
    """Apply ``BL_`` overrides to scalar fields. Returns (config, path -> env var name).

    ``BL_JOB``, ``BL_SCHEDULE``, ``BL_JITTER``, ``BL_RECIPE`` and a few aliases
    (``BL_LOG_LEVEL``, ``BL_REPORT_URL``, ``BL_HEALTH_PORT``) set top-level scalars.
    Any other scalar is ``BL_<SECTION>__<FIELD>[__<FIELD>...]``, e.g.
    ``BL_DESTINATION__TIERS__DAILY__BUCKET``. Lists (sources, recipients, exclude) are
    YAML-only.
    """
    result = dict(raw)
    origins: dict[tuple[str, ...], str] = {}
    errors: list[str] = []
    wanted: dict[str, tuple[str, ...]] = {}

    for name in sorted(environ):
        if name in _TOP_LEVEL_OVERRIDES:
            wanted[name] = _TOP_LEVEL_OVERRIDES[name]
        elif name in _ALIAS_OVERRIDES:
            wanted[name] = _ALIAS_OVERRIDES[name]
        elif name.startswith("BL_") and "__" in name:
            parts = tuple(name[3:].lower().split("__"))
            if not all(parts):
                errors.append(f"{name}: empty field name in override")
                continue
            if parts[0] in _YAML_ONLY:
                errors.append(f"{name}: {parts[0]} is a list or structured field; set it in YAML")
                continue
            wanted[name] = parts

    for name, path in wanted.items():
        node = result
        for key in path[:-1]:
            child = node.get(key)
            if child is None:
                child = {}
            elif not isinstance(child, dict):
                errors.append(f"{name}: '{key}' is not a section in the config file")
                break
            else:
                child = dict(child)
            node[key] = child
            node = child
        else:
            node[path[-1]] = environ[name]
            origins[path] = name

    if errors:
        raise ConfigError(errors)
    return result, origins


def format_validation_error(
    exc: ValidationError,
    raw: dict[str, Any],
    origins: Mapping[tuple[str, ...], str] | None = None,
) -> list[str]:
    """One readable sentence per problem, naming the field (sources by their name)."""
    sources = raw.get("sources") if isinstance(raw.get("sources"), list) else []
    messages: list[str] = []
    for err in exc.errors():
        loc = list(err["loc"])
        shown: list[str] = []
        i = 0
        while i < len(loc):
            part = loc[i]
            if part == "sources" and i + 1 < len(loc) and isinstance(loc[i + 1], int):
                index = loc[i + 1]
                name = None
                if index < len(sources) and isinstance(sources[index], dict):
                    name = sources[index].get("name")
                shown.append(f"sources.{name}" if name else f"sources[{index}]")
                i += 2
                # Pydantic inserts the matched union tag (e.g. 'postgres'); skip it.
                if i < len(loc) and isinstance(loc[i], str) and loc[i] in _SOURCE_TAGS:
                    i += 1
                continue
            shown.append(str(part))
            i += 1
        field = ".".join(shown)
        msg = _friendly(err)
        text = f"{field}: {msg}" if field else msg
        origin = _origin_for(tuple(str(p) for p in loc), origins or {})
        if origin:
            text += f" (set by {origin})"
        messages.append(text)
    return messages


_SOURCE_TAGS = {"postgres", "mysql", "sqlite", "files", "dir", "command"}


def _origin_for(loc: tuple[str, ...], origins: Mapping[tuple[str, ...], str]) -> str | None:
    for path, name in origins.items():
        if loc[: len(path)] == path:
            return name
    return None


def _friendly(err: Any) -> str:
    kind = err["type"]
    msg: str = err["msg"]
    if kind == "missing":
        return "required field is missing"
    if kind == "extra_forbidden":
        return "unknown field"
    if kind == "union_tag_not_found":
        return f"'type' is required; expected one of {', '.join(sorted(_SOURCE_TAGS))}"
    return msg.removeprefix("Value error, ")


def load_config_text(
    text: str,
    source: str = "config",
    environ: Mapping[str, str] | None = None,
    recipes_directory: Path | None = None,
) -> AgentConfig:
    env = os.environ if environ is None else environ
    _guard_identity(text, source, env)
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError([f"{source}: not valid YAML ({_yaml_reason(exc)})"]) from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError([f"{source}: expected a mapping at the top level"])

    raw, origins = apply_env_overrides(raw, env)
    raw = expand_recipe(raw, recipes_directory)
    try:
        config = AgentConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc, raw, origins)) from None

    recipients_file = config.encryption.recipients_file
    if recipients_file and Path(recipients_file).is_file():
        _guard_identity(Path(recipients_file).read_text(encoding="utf-8"), recipients_file, {})
    return config


def _yaml_reason(exc: yaml.YAMLError) -> str:
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or "syntax error"
    return f"line {mark.line + 1}: {problem}" if mark is not None else str(problem)


def load_config(
    path: str | Path,
    environ: Mapping[str, str] | None = None,
    recipes_directory: Path | None = None,
) -> AgentConfig:
    config_file = Path(path)
    try:
        text = config_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            [f"config file {config_file} not found (set BL_CONFIG or --config)"]
        ) from None
    except OSError as exc:
        raise ConfigError([f"config file {config_file} can't be read: {exc.strerror}"]) from None
    return load_config_text(text, str(config_file), environ, recipes_directory)


class _Dumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings as literal blocks."""


def _str_representer(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str_representer)


def dump_config(config: AgentConfig) -> str:
    """The expanded, validated config as YAML. Holds env var names, never values."""
    data = config.model_dump(mode="json", exclude_none=True)
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=100)
