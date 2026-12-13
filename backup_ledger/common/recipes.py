"""Recipe loading and expansion (design §4.2.2).

A recipe is a YAML preset that expands into sources. Expansion is plain string
substitution of ``${param}`` plus a merge of per-source overrides; there are no
conditionals or loops.
"""

import copy
import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from backup_ledger.common.errors import ConfigError

_RECIPE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PARAM_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SYSTEM_RECIPES_DIR = Path("/usr/share/backup-ledger/recipes")


class Recipe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    # name -> default; a value of null means the param is required.
    params: dict[str, str | int | float | bool | None] = {}
    # Values for the required params, used only to validate the recipe itself in CI.
    example_params: dict[str, str | int | float | bool] = {}
    sources: list[dict[str, Any]]
    restore_notes: str | None = None


def recipes_dir() -> Path:
    """Where recipes live: ``BL_RECIPES_DIR``, then the installed locations, then the repo."""
    override = os.environ.get("BL_RECIPES_DIR")
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    for candidate in (
        _SYSTEM_RECIPES_DIR,
        here.parents[1] / "_recipes",  # packaged in the wheel
        here.parents[2] / "recipes",  # source checkout / editable install
    ):
        if candidate.is_dir():
            return candidate
    return _SYSTEM_RECIPES_DIR


def load_recipe(name: str, directory: Path | None = None) -> Recipe:
    if not _RECIPE_NAME_RE.match(name):
        raise ConfigError([f"recipe: '{name}' is not a valid recipe name"])
    path = (directory or recipes_dir()) / f"{name}.yml"
    if not path.is_file():
        raise ConfigError([f"recipe: no recipe named '{name}' (looked for {path})"])
    return parse_recipe_file(path, expected_name=name)


def parse_recipe_file(path: Path, expected_name: str | None = None) -> Recipe:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        recipe = Recipe.model_validate(raw)
    except yaml.YAMLError as exc:
        raise ConfigError([f"recipe {path.name}: not valid YAML ({exc})"]) from None
    except ValidationError as exc:
        raise ConfigError(
            [f"recipe {path.name}: {_loc(e['loc'])}: {e['msg']}" for e in exc.errors()]
        ) from None
    if expected_name is not None and recipe.name != expected_name:
        raise ConfigError([f"recipe {path.name}: name '{recipe.name}' must match the file name"])
    return recipe


def _loc(loc: tuple[Any, ...]) -> str:
    return ".".join(str(p) for p in loc) or "(recipe)"


def _substitute(value: Any, params: dict[str, str], recipe: str) -> Any:
    """Substitute ``${param}`` in string fields only."""
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in params:
                raise ConfigError([f"recipe {recipe}: unknown param '${{{key}}}' in the recipe"])
            return params[key]

        return _PARAM_RE.sub(replace, value)
    if isinstance(value, list):
        return [_substitute(v, params, recipe) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, params, recipe) for k, v in value.items()}
    return value


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Maps merge recursively; lists and scalars replace."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def resolve_params(recipe: Recipe, given: dict[str, Any]) -> dict[str, str]:
    errors: list[str] = []
    for key in given:
        if key not in recipe.params:
            errors.append(f"params.{key}: recipe '{recipe.name}' has no param '{key}'")
    resolved: dict[str, str] = {}
    for key, default in recipe.params.items():
        value = given.get(key, default)
        if value is None:
            errors.append(f"params.{key}: recipe '{recipe.name}' requires this param")
        elif isinstance(value, (dict, list)):
            errors.append(f"params.{key}: expected a single value")
        else:
            resolved[key] = str(value).lower() if isinstance(value, bool) else str(value)
    if errors:
        raise ConfigError(errors)
    return resolved


def expand_recipe(raw: dict[str, Any], directory: Path | None = None) -> dict[str, Any]:
    """Expand ``recipe`` / ``params`` / ``overrides`` in a raw job config.

    Returns a new dict with ``sources`` filled in and ``params`` / ``overrides`` removed.
    A config without ``recipe`` is returned unchanged unless it sets params or overrides.
    """
    expanded = copy.deepcopy(raw)
    recipe_name = expanded.get("recipe")
    params = expanded.pop("params", None)
    overrides = expanded.pop("overrides", None)

    if recipe_name is None:
        stray = [k for k, v in (("params", params), ("overrides", overrides)) if v is not None]
        if stray:
            raise ConfigError([f"{stray[0]}: set without 'recipe'; nothing to apply it to"])
        return expanded
    if not isinstance(recipe_name, str):
        raise ConfigError(["recipe: expected a recipe name"])
    if params is not None and not isinstance(params, dict):
        raise ConfigError(["params: expected a mapping of param name to value"])
    if overrides is not None and not isinstance(overrides, dict):
        raise ConfigError(["overrides: expected a mapping keyed by source name"])

    recipe = load_recipe(recipe_name, directory)
    resolved = resolve_params(recipe, params or {})
    sources = _substitute(copy.deepcopy(recipe.sources), resolved, recipe.name)

    errors: list[str] = []
    by_name = {s.get("name"): i for i, s in enumerate(sources)}
    for source_name, override in (overrides or {}).items():
        if source_name not in by_name:
            errors.append(
                f"overrides.{source_name}: recipe '{recipe.name}' has no source "
                f"named '{source_name}' (sources: {', '.join(map(str, by_name))})"
            )
        elif not isinstance(override, dict):
            errors.append(f"overrides.{source_name}: expected a mapping of fields to override")
        else:
            index = by_name[source_name]
            sources[index] = _merge(sources[index], override)

    extra = expanded.get("sources") or []
    if not isinstance(extra, list):
        errors.append("sources: expected a list")
        extra = []
    for item in extra:
        name = item.get("name") if isinstance(item, dict) else None
        if name in by_name:
            errors.append(
                f"sources.{name}: collides with a source of recipe '{recipe.name}'; "
                f"rename it, or change the recipe's source with overrides.{name}"
            )
    if errors:
        raise ConfigError(errors)

    expanded["sources"] = sources + extra
    if recipe.restore_notes:
        expanded["recipe_restore_notes"] = _substitute(recipe.restore_notes, resolved, recipe.name)
    return expanded
