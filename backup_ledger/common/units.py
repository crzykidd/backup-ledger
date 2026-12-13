"""Duration and size parsing and formatting (``30s``, ``10m``, ``24h``, ``3d``; ``64MiB``)."""

import re

_DURATION_RE = re.compile(r"^(\d+)\s*([smhd])$")
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

_SIZE_RE = re.compile(r"^(\d+)\s*(B|KiB|MiB|GiB|TiB)?$")
_SIZE_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}


def parse_duration(value: object) -> int:
    """Return seconds. Accepts ``30s``, ``10m``, ``24h``, ``3d`` (or a bare int of seconds)."""
    if isinstance(value, bool):
        raise ValueError("expected a duration such as 30s, 10m, 24h or 3d")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("a duration can't be negative")
        return value
    if isinstance(value, str):
        match = _DURATION_RE.match(value.strip())
        if match:
            return int(match.group(1)) * _DURATION_UNITS[match.group(2)]
    raise ValueError("expected a duration such as 30s, 10m, 24h or 3d")


def format_duration(seconds: int) -> str:
    """Render seconds with the largest unit that divides evenly."""
    if seconds == 0:
        return "0s"
    for unit in ("d", "h", "m"):
        if seconds % _DURATION_UNITS[unit] == 0:
            return f"{seconds // _DURATION_UNITS[unit]}{unit}"
    return f"{seconds}s"


def parse_size(value: object) -> int:
    """Return bytes. Accepts ``64MiB``, ``512KiB``, ``1GiB`` (or a bare int of bytes)."""
    if isinstance(value, bool):
        raise ValueError("expected a size such as 64MiB")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("a size can't be negative")
        return value
    if isinstance(value, str):
        match = _SIZE_RE.match(value.strip())
        if match:
            return int(match.group(1)) * _SIZE_UNITS[match.group(2) or "B"]
    raise ValueError("expected a size such as 64MiB (units: B, KiB, MiB, GiB, TiB)")


def format_size(size: int) -> str:
    for unit in ("TiB", "GiB", "MiB", "KiB"):
        if size % _SIZE_UNITS[unit] == 0 and size >= _SIZE_UNITS[unit]:
            return f"{size // _SIZE_UNITS[unit]}{unit}"
    return f"{size}B"
