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

Folder mode (``select_type: dir``): the candidates are the immediate subdirectories of
``path`` matching ``include`` (top-level files are never candidates). With
``complete_marker`` a folder only counts once that file exists in it, and ``min_age`` and
``new_since_last`` use the marker's mtime (otherwise the folder's own mtime). The whole
chosen folder is copied, empty subdirectories included, to ``<staging>/<folder name>/``;
a file in it that cannot be read fails the source. ``max_age``, in either mode, fails the
source when no eligible candidate is newer than that (the app's own backup has not run).

Files in ``path`` are only ever read, never deleted or modified. Names are not logged.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    find_empty_dirs,
    hash_tree,
)
from backup_ledger.agent.sources.files import MAX_NAMED_UNREADABLE, _Copier
from backup_ledger.common.config import DirSource, FilesSource
from backup_ledger.common.units import format_duration


def state_path(staging_dir: Path, name: str, state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else staging_dir.parent.parent
    return base / "source-state" / f"{name}.json"


def _read_marker(path: Path) -> int | None:
    try:
        return int(json.loads(path.read_text())["last_mtime_ns"])
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        return None


@dataclass
class Candidates:
    """What a ``dir`` source sees in ``path`` right now (shared with ``check``)."""

    #: Matched ``include`` (and were files, or folders, per ``select_type``).
    matching: int = 0
    #: Folder mode with a marker: matched but the marker file is missing.
    incomplete: int = 0
    #: Old enough (``min_age``), as ``(time_ns, name)`` sorted oldest first.
    eligible: list[tuple[int, str]] = field(default_factory=list)
    #: Complete candidates still younger than ``min_age``.
    too_young: int = 0


def find_candidates(cfg: DirSource, now_ns: int | None = None) -> Candidates:
    """List the candidates in ``cfg.path``. ``path`` must be a readable directory."""
    now = time.time_ns() if now_ns is None else now_ns
    cutoff_ns = now - cfg.min_age * 1_000_000_000
    out = Candidates()
    folders = cfg.select_type == "dir"
    for entry in os.scandir(cfg.path):
        if not fnmatch.fnmatchcase(entry.name, cfg.include):
            continue
        try:
            if folders:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            elif not entry.is_file():
                continue
            out.matching += 1
            if folders and cfg.complete_marker:
                try:
                    stamp = os.stat(os.path.join(entry.path, cfg.complete_marker)).st_mtime_ns
                except OSError:
                    out.incomplete += 1
                    continue
            else:
                stamp = entry.stat().st_mtime_ns
        except OSError:
            continue
        if stamp <= cutoff_ns:
            out.eligible.append((stamp, entry.name))
        else:
            out.too_young += 1
    out.eligible.sort()
    return out


def what(cfg: DirSource) -> str:
    return "folder" if cfg.select_type == "dir" else "file"


def max_age_message(cfg: DirSource, newest_ns: int, now_ns: int | None = None) -> str | None:
    """The failure text when the newest eligible candidate is older than ``max_age``."""
    if cfg.max_age is None:
        return None
    now = time.time_ns() if now_ns is None else now_ns
    age_s = max(0, (now - newest_ns) // 1_000_000_000)
    if age_s <= cfg.max_age:
        return None
    return (
        f"the newest {'complete ' if cfg.complete_marker else ''}{what(cfg)} matching "
        f"{cfg.include} is {format_duration(age_s)} old, older than max_age "
        f"{format_duration(cfg.max_age)}: the app's own backup has not run"
    )


class DirPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "dir"
    config_model: ClassVar[type[DirSource]] = DirSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: DirSource = config
        root = Path(cfg.path)
        if not root.is_dir():
            raise SourceError(f"dir source path {cfg.path} is not a directory")
        found = find_candidates(cfg)
        candidates = found.eligible
        kind = what(cfg)
        if not candidates:
            if cfg.complete_marker and found.incomplete and not found.too_young:
                raise SourceError(
                    f"no complete folder matching {cfg.include} "
                    f"({found.incomplete} without {cfg.complete_marker})"
                    + (f"; max_age {format_duration(cfg.max_age)}" if cfg.max_age else "")
                    + ": the app's own backup has not run"
                )
            raise SourceError(
                f"no {'complete ' if cfg.complete_marker else ''}{kind} matching {cfg.include} "
                f"older than min_age {cfg.min_age}s"
            )
        too_old = max_age_message(cfg, candidates[-1][0])
        if too_old:
            raise SourceError(too_old)

        marker_file = state_path(staging_dir, cfg.name, ctx.state_dir)
        selected = candidates[-1:]
        if cfg.select == "new_since_last":
            marker = _read_marker(marker_file)
            if marker is not None:
                selected = [c for c in candidates if c[0] > marker]
                if not selected:
                    raise SourceError(
                        f"no new {kind} matching {cfg.include} since the last run, "
                        f"older than min_age {cfg.min_age}s"
                    )

        warnings: list[str] = []
        empty_dirs: list[str] = []
        if cfg.select_type == "dir":
            warnings.extend(self._copy_folders(cfg, root, staging_dir, selected))
            empty_dirs = find_empty_dirs(staging_dir)
        else:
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
        meta: dict[str, Any] = {"selected": len(selected), "newest_mtime": newest / 1e9}
        if cfg.select_type == "dir":
            meta["select_type"] = "dir"
            meta["folders"] = [name for _, name in selected]
        return CollectResult(
            files=files,
            empty_dirs=empty_dirs,
            meta=meta,
            warnings=warnings,
            pending=(
                {"last_mtime_ns": newest, "marker_path": str(marker_file)}
                if cfg.select == "new_since_last"
                else {}
            ),
        )

    @staticmethod
    def _copy_folders(
        cfg: DirSource, root: Path, staging_dir: Path, selected: list[tuple[int, str]]
    ) -> list[str]:
        """Copy each chosen folder whole (empty subdirs too) to ``staging_dir/<name>``."""
        warnings: list[str] = []
        denied: list[str] = []
        changed = 0
        special = 0
        for stamp, name in selected:
            src = root / name
            fcfg = FilesSource(name=cfg.name, type="files", path=str(src))
            copier = _Copier(fcfg, src, staging_dir / name)
            copier.copy_dir(src, staging_dir / name, "")
            for d, mode in reversed(copier.final_dir_modes):
                os.chmod(d, mode)
            denied += [f"{name}/{p}" for p in copier.denied]
            changed += copier.changed
            special += copier.skipped_special
            if cfg.complete_marker:
                try:
                    now_stamp = (src / cfg.complete_marker).stat().st_mtime_ns
                except OSError:
                    now_stamp = None
                if now_stamp != stamp:
                    warnings.append("1 selected folder changed while being copied")
        if denied:
            shown = ", ".join(denied[:MAX_NAMED_UNREADABLE])
            more = len(denied) - MAX_NAMED_UNREADABLE
            raise SourceError(
                f"{len(denied)} file(s) or director(ies) could not be read "
                f"(first: {shown}{f', and {more} more' if more > 0 else ''}); run the "
                "sidecar as a uid that can read them (compose user:)"
            )
        if changed:
            warnings.append(f"{changed} file(s) changed while being copied")
        if special:
            warnings.append(f"{special} special file(s) skipped")
        return warnings

    def commit(self, config: Any, result: CollectResult, ctx: SourceContext) -> None:
        if "marker_path" not in result.pending:
            return
        marker_file = Path(result.pending["marker_path"])
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_mtime_ns": int(result.pending["last_mtime_ns"])}))
        tmp.replace(marker_file)

    def restore_steps(self, meta: dict[str, Any]) -> str:
        folders = meta.get("folders")
        if folders:
            shown = ", ".join(f"{f}/" for f in folders)
            return (
                f"Hand the folder(s) {shown} in this source's directory back to the app's own "
                "restore (copy a folder to where the app expects its backups and run the "
                "app's restore command against it)."
            )
        return (
            "Hand the file(s) in this source's directory back to the app's own restore "
            "(for example, upload the app's backup file in its UI)."
        )
