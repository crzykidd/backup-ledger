"""``dir`` primitive: ship files an app already produced (design §4.2.1).

Looks at files directly inside ``path`` (non-recursive) matching the ``include`` glob
and unchanged for at least ``min_age`` seconds. ``select: newest`` ships the single
newest one; ``select: new_since_last`` ships every one newer than the last shipped.

State for ``new_since_last``: a small JSON file at
``<state_dir>/source-state/<source name>.json`` holding ``{"last_mtime_ns": <int>}``, the
newest mtime shipped so far (``state_dir`` is ``ctx.state_dir``; without it, as in unit
tests, ``staging_dir.parent.parent``). ``collect`` only reads it and returns the new value
in ``CollectResult.pending``; ``commit`` writes it after a successful run, so a failed
upload re-ships the same files. With no state file yet, the first run ships only the
newest eligible file.

Files in ``path`` are only ever read, never deleted or modified. Names are not logged.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, ClassVar

from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    hash_tree,
)
from backup_ledger.common.config import DirSource


def state_path(staging_dir: Path, name: str, state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else staging_dir.parent.parent
    return base / "source-state" / f"{name}.json"


def _read_marker(path: Path) -> int | None:
    try:
        return int(json.loads(path.read_text())["last_mtime_ns"])
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        return None


class DirPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "dir"
    config_model: ClassVar[type[DirSource]] = DirSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: DirSource = config
        root = Path(cfg.path)
        if not root.is_dir():
            raise SourceError(f"dir source path {cfg.path} is not a directory")
        cutoff_ns = time.time_ns() - cfg.min_age * 1_000_000_000
        candidates: list[tuple[int, str]] = []
        for entry in os.scandir(root):
            if not fnmatch.fnmatchcase(entry.name, cfg.include):
                continue
            try:
                if not entry.is_file():
                    continue
                mtime = entry.stat().st_mtime_ns
            except OSError:
                continue
            if mtime <= cutoff_ns:
                candidates.append((mtime, entry.name))
        if not candidates:
            raise SourceError(f"no file matching {cfg.include} older than min_age {cfg.min_age}s")
        candidates.sort()

        marker_file = state_path(staging_dir, cfg.name, ctx.state_dir)
        selected = candidates[-1:]
        if cfg.select == "new_since_last":
            marker = _read_marker(marker_file)
            if marker is not None:
                selected = [c for c in candidates if c[0] > marker]
                if not selected:
                    raise SourceError(
                        f"no new file matching {cfg.include} since the last run, "
                        f"older than min_age {cfg.min_age}s"
                    )

        warnings: list[str] = []
        for mtime, name in selected:
            src = root / name
            dst = staging_dir / name
            shutil.copyfile(src, dst)
            if src.stat().st_mtime_ns != mtime:
                warnings.append("1 selected file changed while being copied")
            shutil.copystat(src, dst)
        newest = selected[-1][0]

        files = hash_tree(staging_dir)
        ctx.log.info(
            "dir collect done: %d file(s), %d bytes", len(files), sum(f.size for f in files)
        )
        return CollectResult(
            files=files,
            meta={"selected": len(selected), "newest_mtime": newest / 1e9},
            warnings=warnings,
            pending=(
                {"last_mtime_ns": newest, "marker_path": str(marker_file)}
                if cfg.select == "new_since_last"
                else {}
            ),
        )

    def commit(self, config: Any, result: CollectResult, ctx: SourceContext) -> None:
        if "marker_path" not in result.pending:
            return
        marker_file = Path(result.pending["marker_path"])
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_mtime_ns": int(result.pending["last_mtime_ns"])}))
        tmp.replace(marker_file)

    def restore_steps(self, meta: dict[str, Any]) -> str:
        return (
            "Hand the file(s) in this source's directory back to the app's own restore "
            "(for example, upload the app's backup file in its UI)."
        )
