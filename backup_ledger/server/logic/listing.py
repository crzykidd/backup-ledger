"""Bucket lister. Uses a list-only key and calls ``ListObjectVersions`` and nothing else."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ObjectVersion:
    key: str
    version_id: str
    size: int
    last_modified: datetime
    is_latest: bool


@dataclass(frozen=True)
class DeleteMarker:
    key: str
    version_id: str
    last_modified: datetime
    is_latest: bool


class ListingError(Exception):
    """Listing failed. The message never contains the key and shows the key id's last 4 chars."""


def mask_key_id(key_id: str) -> str:
    return f"...{key_id[-4:]}" if key_id else "(none)"


def _redact(text: str, key_id: str, key: str) -> str:
    for secret in (key, key_id):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    return text


def list_versions(
    endpoint: str,
    region: str,
    key_id: str,
    key: str,
    bucket: str,
    prefix: str,
    *,
    client=None,
) -> tuple[list[ObjectVersion], list[DeleteMarker]]:
    """List every version and delete marker under ``prefix``.

    ``client`` is for tests only; production callers leave it unset.
    """
    try:
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3",
                endpoint_url=endpoint or None,
                region_name=region or None,
                aws_access_key_id=key_id,
                aws_secret_access_key=key,
                config=Config(retries={"max_attempts": 3, "mode": "standard"}, read_timeout=30),
            )
        versions: list[ObjectVersion] = []
        markers: list[DeleteMarker] = []
        paginator = client.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for v in page.get("Versions", []):
                versions.append(
                    ObjectVersion(
                        key=v["Key"],
                        version_id=v.get("VersionId", "null"),
                        size=int(v.get("Size", 0)),
                        last_modified=v["LastModified"],
                        is_latest=bool(v.get("IsLatest", False)),
                    )
                )
            for m in page.get("DeleteMarkers", []):
                markers.append(
                    DeleteMarker(
                        key=m["Key"],
                        version_id=m.get("VersionId", "null"),
                        last_modified=m["LastModified"],
                        is_latest=bool(m.get("IsLatest", False)),
                    )
                )
        return versions, markers
    except Exception as exc:
        code = ""
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            code = str(response.get("Error", {}).get("Code", ""))
        detail = code or type(exc).__name__
        msg = _redact(str(exc), key_id, key)
        raise ListingError(
            f"listing bucket {bucket!r} failed (key id {mask_key_id(key_id)}): {detail}: {msg}"[
                :500
            ]
        ) from None
