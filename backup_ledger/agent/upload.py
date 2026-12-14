"""Upload (design §4.5): plain S3 PutObject / multipart with a write-only key.

This module calls ``put_object``, ``create_multipart_upload``, ``upload_part``,
``complete_multipart_upload`` and ``abort_multipart_upload`` and nothing else: no list,
head or get, so the "no read, no list" property is visible in the code.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from backup_ledger.common.config import AgentConfig, TierConfig

log = logging.getLogger("backup_ledger.upload")

RETRIES = 2  # retries after the first attempt
MAX_PARTS = 10_000
_RETRYABLE_CODES = {"RequestTimeout", "RequestTimeTooSkewed", "SlowDown", "InternalError"}


class UploadError(Exception):
    """An upload failed. The message names the tier and the error code, never a secret."""


@dataclass(frozen=True)
class UploadOutcome:
    tier: str
    bucket: str
    object_key: str
    etag: str
    bytes: int


def tier_credentials(
    tier_name: str, tier: TierConfig, environ: Mapping[str, str]
) -> tuple[str, str]:
    key_id, key = environ.get(tier.key_id_env), environ.get(tier.key_env)
    missing = [n for n, v in ((tier.key_id_env, key_id), (tier.key_env, key)) if not v]
    if missing:
        raise UploadError(f"tier {tier_name}: environment variable {', '.join(missing)} is not set")
    return key_id or "", key or ""


def make_client(config: AgentConfig, tier_name: str, environ: Mapping[str, str]) -> Any:
    """One S3 client per tier, using that tier's own key."""
    tier = config.destination.tiers.configured()[tier_name]
    key_id, key = tier_credentials(tier_name, tier, environ)
    extra: dict[str, Any] = {}
    if config.destination.checksum == "md5":
        extra = {
            "request_checksum_calculation": "when_required",
            "response_checksum_validation": "when_required",
        }
    return boto3.client(
        "s3",
        endpoint_url=config.destination.endpoint,
        region_name=config.destination.region,
        aws_access_key_id=key_id,
        aws_secret_access_key=key,
        config=Config(signature_version="s3v4", retries={"max_attempts": 1}, **extra),
    )


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
        return status >= 500 or exc.response.get("Error", {}).get("Code") in _RETRYABLE_CODES
    return isinstance(exc, BotoCoreError)  # connection reset, timeout, DNS, ...


def _with_retries[T](
    fn: Callable[[], T], *, sleep: Callable[[float], None], what: str, retries: int = RETRIES
) -> T:
    for attempt in range(retries + 1):
        try:
            return fn()
        except (ClientError, BotoCoreError) as exc:
            if attempt >= retries or not _is_retryable(exc):
                raise
            delay = 2.0 * 2**attempt
            log.warning("%s failed (%s); retrying in %.0fs", what, _describe(exc), delay)
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


def _describe(exc: BaseException) -> str:
    """Short, secret-free description of a boto error."""
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", "?")
        return f"{error.get('Code', 'error')}, HTTP {status}"
    return type(exc).__name__


def _md5_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()


def upload_file(
    client: Any,
    *,
    tier: str,
    bucket: str,
    key: str,
    path: Path,
    part_size: int,
    checksum: str = "md5",
    sleep: Callable[[float], None] = time.sleep,
) -> UploadOutcome:
    """PutObject ``path`` (multipart above ``part_size``). Raises ``UploadError``."""
    size = path.stat().st_size
    md5 = checksum == "md5"
    try:
        if size <= part_size:
            etag = _put_single(client, bucket, key, path, md5, sleep)
        else:
            etag = _put_multipart(client, bucket, key, path, size, part_size, md5, sleep)
    except (ClientError, BotoCoreError) as exc:
        raise UploadError(
            f"tier {tier}: upload to bucket {bucket} failed ({_describe(exc)})"
        ) from None
    return UploadOutcome(tier, bucket, key, etag, size)


def _put_single(
    client: Any, bucket: str, key: str, path: Path, md5: bool, sleep: Callable[[float], None]
) -> str:
    body = path.read_bytes()
    params: dict[str, Any] = {"Bucket": bucket, "Key": key, "Body": body}
    if md5:
        params["ContentMD5"] = _md5_b64(body)
    response = _with_retries(lambda: client.put_object(**params), sleep=sleep, what="PutObject")
    return str(response.get("ETag", "")).strip('"')


def _put_multipart(
    client: Any,
    bucket: str,
    key: str,
    path: Path,
    size: int,
    part_size: int,
    md5: bool,
    sleep: Callable[[float], None],
) -> str:
    part_size = max(part_size, -(-size // MAX_PARTS))  # stay within 10,000 parts
    created = _with_retries(
        lambda: client.create_multipart_upload(Bucket=bucket, Key=key),
        sleep=sleep,
        what="CreateMultipartUpload",
    )
    upload_id = created["UploadId"]
    try:
        parts: list[dict[str, Any]] = []
        with path.open("rb") as f:
            number = 0
            while chunk := f.read(part_size):
                number += 1
                params: dict[str, Any] = {
                    "Bucket": bucket,
                    "Key": key,
                    "UploadId": upload_id,
                    "PartNumber": number,
                    "Body": chunk,
                }
                if md5:
                    params["ContentMD5"] = _md5_b64(chunk)
                response = _with_retries(
                    lambda p=params: client.upload_part(**p),
                    sleep=sleep,
                    what=f"UploadPart {number}",
                )
                parts.append({"ETag": response["ETag"], "PartNumber": number})
        done = _with_retries(
            lambda: client.complete_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
            ),
            sleep=sleep,
            what="CompleteMultipartUpload",
        )
    except BaseException:
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except (ClientError, BotoCoreError) as exc:
            log.warning(
                "could not abort multipart upload (%s); the provider rule cleans it", _describe(exc)
            )
        raise
    return str(done.get("ETag", "")).strip('"')
