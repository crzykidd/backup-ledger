"""Local bundle retention (design §4.7). Local files only; never anything remote."""

from __future__ import annotations

import logging
from pathlib import Path

from backup_ledger.agent.bundle import BUNDLE_SUFFIX

log = logging.getLogger("backup_ledger.localcopies")


def list_bundles(path: Path) -> list[Path]:
    """Local bundles, newest first (names start with a UTC timestamp)."""
    if not path.is_dir():
        return []
    return sorted((p for p in path.iterdir() if p.name.endswith(BUNDLE_SUFFIX)), reverse=True)


def prune_local(path: Path, keep: int) -> list[Path]:
    """Keep the newest ``keep`` bundles in ``path``, delete the rest. Returns the deleted."""
    deleted: list[Path] = []
    if path.is_dir():
        for stray in path.glob("*.part"):  # left by a crashed run
            stray.unlink(missing_ok=True)
    for old in list_bundles(path)[max(keep, 0) :]:
        try:
            old.unlink()
            deleted.append(old)
        except OSError as exc:
            log.warning("could not delete local bundle %s: %s", old.name, exc.strerror)
    return deleted
