"""Manifest and ``content_hash`` (design §4.3)."""

from __future__ import annotations

import hashlib
import json
import socket
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from backup_ledger.agent.sources.base import CollectedFile
from backup_ledger.common.state import format_ts

MANIFEST_FORMAT = 1
API_REVISION = 1
MANIFEST_NAME = "manifest.json"


class UnsafePath(ValueError):
    """A primitive returned a file path that could escape its staging directory."""


@dataclass
class CollectedSource:
    name: str
    type: str
    status: str  # "ok" | "warning" | "failed"
    files: list[CollectedFile] = field(default_factory=list)
    empty_dirs: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)


def check_relative_path(path: str) -> str:
    """Return ``path`` if it is a plain relative POSIX path with no ``..`` parts."""
    parts = PurePosixPath(path).parts
    if not path or path.startswith("/") or "\\" in path or ".." in parts or "\x00" in path:
        raise UnsafePath("a source reported a file path outside its own directory")
    return path


def content_hash(sources: Iterable[CollectedSource]) -> str:
    """SHA-256 of the canonical JSON of ``[source, path, size, sha256]``, sorted.

    Covers collected content only: not mtimes, tar metadata, host, run id or versions.
    Empty directories count (as ``[source, "<path>/", 0, ""]``), so adding or removing one
    changes the hash.
    The manifest itself is not part of it.
    """
    sources = list(sources)
    rows = [[s.name, f.path, f.size, f.sha256] for s in sources for f in s.files]
    # An empty directory is a row with a trailing "/" and no content. Trees with none hash
    # exactly as before, so upgrading the agent does not force a re-upload.
    rows += [[s.name, d + "/", 0, ""] for s in sources for d in s.empty_dirs]
    rows.sort(key=lambda r: (r[0], r[1]))
    canonical = json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def tar_name(source: str, path: str) -> str:
    return f"sources/{source}/{path}"


def build_manifest(
    *,
    job: str,
    run_id: str,
    created_at: datetime,
    agent_version: str,
    recipe: str | None,
    tiers: Sequence[str],
    sources: Sequence[CollectedSource],
    host: str | None = None,
) -> dict[str, Any]:
    return {
        "format": MANIFEST_FORMAT,
        "job": job,
        "host": host if host is not None else socket.gethostname(),
        "run_id": run_id,
        "tiers": list(tiers),
        "content_hash": content_hash(sources),
        "created_at": format_ts(created_at),
        "agent_version": agent_version,
        "api_revision": API_REVISION,
        "recipe": recipe,
        "sources": [
            {
                "name": s.name,
                "type": s.type,
                "status": s.status,
                "meta": s.meta,
                "warnings": s.warnings,
                "files": [
                    {"path": tar_name(s.name, f.path), "size": f.size, "sha256": f.sha256}
                    for f in sorted(s.files, key=lambda f: f.path)
                ],
                "empty_dirs": [tar_name(s.name, d) for d in sorted(s.empty_dirs)],
            }
            for s in sources
        ],
    }


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()
