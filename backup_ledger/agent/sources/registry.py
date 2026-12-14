"""Primitive registry: the ``backup_ledger.sources`` entry-point group."""

from __future__ import annotations

from importlib.metadata import entry_points

from backup_ledger.agent.sources.base import SourcePrimitive

GROUP = "backup_ledger.sources"


class UnknownSourceType(LookupError):
    pass


def registered_primitives() -> dict[str, type[SourcePrimitive]]:
    """Map type name -> primitive class, from installed entry points."""
    return {ep.name: ep.load() for ep in entry_points(group=GROUP)}


def get_primitive(type_name: str) -> SourcePrimitive:
    """Instantiate the primitive registered for ``type_name``."""
    eps = {ep.name: ep for ep in entry_points(group=GROUP)}
    if type_name not in eps:
        known = ", ".join(sorted(eps)) or "none"
        raise UnknownSourceType(
            f"no source primitive registered for type '{type_name}' (known: {known})"
        )
    return eps[type_name].load()()
