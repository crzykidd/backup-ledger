"""Error-string redaction (design §5.5).

Applied on the agent to every ``error`` string and to any log line that carries
subprocess output, so secrets never leave the host in a report.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"
MAX_ERROR_BYTES = 2048
# Values shorter than this are not masked literally: they would mangle ordinary text.
MIN_SECRET_LEN = 4

_URL_USERINFO = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]*@")
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(?:(?:bearer|basic|token)\s+)?[^\s,;'\"]+"
)
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
_AGE_SECRET = re.compile(r"AGE-SECRET-KEY-[A-Z0-9]+")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", re.DOTALL)
_SECRET_PAIR = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:key|token|secret|password|passwd|pwd)[A-Za-z0-9_.-]*)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Mask loaded secret values and the generic secret patterns of §5.5."""
    for value in sorted({s for s in secrets if len(s) >= MIN_SECRET_LEN}, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    text = _PEM.sub(REDACTED, text)
    text = _AGE_SECRET.sub(REDACTED, text)
    text = _URL_USERINFO.sub(rf"\1{REDACTED}@", text)
    text = _AUTH_HEADER.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(rf"\1{REDACTED}", text)
    return _SECRET_PAIR.sub(rf"\1\2{REDACTED}", text)


def cap_error(text: str, limit: int = MAX_ERROR_BYTES) -> str:
    """Truncate to ``limit`` UTF-8 bytes without splitting a character."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[: limit - 3].decode("utf-8", errors="ignore") + "..."


def redact_error(text: str, secrets: Iterable[str]) -> str:
    """Redact, then cap at 2 KiB: the form every reported ``error`` takes."""
    return cap_error(redact(text, secrets))


def secret_values(config: Any, environ: Mapping[str, str]) -> list[str]:
    """Values of every ``*_env`` variable the config names (that are set and non-empty)."""
    names: set[str] = set()
    for tier in config.destination.tiers.configured().values():
        names.update((tier.key_id_env, tier.key_env))
    if config.report is not None:
        names.add(config.report.token_env)
    for source in config.sources:
        password_env = getattr(source, "password_env", None)
        if password_env:
            names.add(password_env)
        names.update(getattr(source, "env", None) or [])
    return sorted({environ[n] for n in names if environ.get(n)})
