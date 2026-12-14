"""``keycheck``: prove each tier's write key is write-only (design §4.5, threat model).

For every configured tier, with that tier's own write key, this makes four *read-type*
calls and expects each to be refused. It never writes, deletes or uploads anything.

Interpretation of each response:

* ``403`` / ``AccessDenied`` (and similar permission codes): **denied**. This is the
  wanted answer.
* The call succeeds: **allowed**, a warning.
* ``get_object`` or ``head_object`` on ``<job>/keycheck-nonexistent`` answers
  ``404``/``NoSuchKey``: **allowed**, a warning. A write-only key should get ``403``
  before the store looks for the key, so a 404 means the key was allowed to look.
* Anything else (network error, ``NoSuchBucket``, bad credentials, a missing env var):
  **could not verify**, also a warning, so an empty result always means "every call was
  denied".
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from backup_ledger.agent import upload
from backup_ledger.common.config import AgentConfig

log = logging.getLogger("backup_ledger.keycheck")

DENIED_CODES = {
    "AccessDenied",
    "Forbidden",
    "403",
    "AllAccessDisabled",
    "UnauthorizedAccess",
    "AccessDeniedException",
}
CALLS_PER_TIER = 4
NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound"}


def _calls(client: Any, bucket: str, job: str) -> list[tuple[str, Callable[[], Any], bool]]:
    """(operation, call, a-404-means-allowed)."""
    probe = f"{job}/keycheck-nonexistent"
    return [
        (
            "ListObjects",
            lambda: client.list_objects_v2(Bucket=bucket, MaxKeys=1, Prefix=f"{job}/"),
            False,
        ),
        ("GetObject", lambda: client.get_object(Bucket=bucket, Key=probe), True),
        ("HeadObject", lambda: client.head_object(Bucket=bucket, Key=probe), True),
        ("HeadBucket", lambda: client.head_bucket(Bucket=bucket), False),
    ]


def _classify(exc: Exception, not_found_means_allowed: bool) -> str:
    """Return ``denied``, ``allowed`` or ``unknown:<detail>``."""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in DENIED_CODES or status == 403:
            return "denied"
        if code == "NoSuchBucket":
            return f"unknown:{code}"
        if not_found_means_allowed and (code in NOT_FOUND_CODES or status == 404):
            return "allowed"
        return f"unknown:{code or status}"
    return f"unknown:{type(exc).__name__}"


def check_keys(config: AgentConfig, environ: Mapping[str, str]) -> list[str]:
    """Warnings, one per call a write key was allowed to make. Empty means write-only."""
    warnings: list[str] = []
    for tier_name, tier in config.destination.tiers.configured().items():
        try:
            client = upload.make_client(config, tier_name, environ)
        except upload.UploadError as exc:
            warnings.append(f"{exc}; cannot check that key")
            continue
        denied: list[str] = []
        for operation, call, not_found_allowed in _calls(client, tier.bucket, config.job):
            try:
                call()
            except (ClientError, BotoCoreError) as exc:
                verdict = _classify(exc, not_found_allowed)
                if verdict == "denied":
                    denied.append(operation)
                elif verdict == "allowed":
                    warnings.append(
                        f"tier {tier_name}: write key can {operation} (a missing key answered "
                        "404, not 403); it should be write-only (see docs/providers.md)"
                    )
                else:
                    warnings.append(
                        f"tier {tier_name}: could not check {operation} "
                        f"({verdict.removeprefix('unknown:')}); verify the key is write-only "
                        "(see docs/providers.md)"
                    )
            else:
                warnings.append(
                    f"tier {tier_name}: write key can {operation}; it should be write-only "
                    "(see docs/providers.md)"
                )
        if denied:
            log.info("tier %s: write key was denied %s, as expected", tier_name, ", ".join(denied))
    return warnings
