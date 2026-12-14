"""``files`` primitive: copy a directory tree into staging (design §4.2.1).

Part 3 tars the whole staging dir, so this copies rather than tars.

Exclude semantics (``exclude`` globs, matched against POSIX paths relative to ``path``):

- ``*`` matches within one path segment, ``?`` one character, ``[...]`` a character class.
- ``**`` matches across segments: ``a/**/b`` matches ``a/b`` and ``a/x/y/b``; a trailing
  ``/**`` matches everything below that directory (and the directory itself is skipped).
- A pattern with no ``/`` matches that name at any depth (``*.db`` skips every ``.db``).
- A pattern containing ``/`` is anchored at the root (``logs/**`` is only the top-level
  ``logs``); a leading ``/`` is allowed and ignored.
- A trailing ``/`` matches directories only.
- An excluded directory is not entered.

``allow_unreadable`` globs use the same matching. A file or directory that cannot be read
fails the run (``SourceError``) unless it matches ``allow_unreadable``, in which case it is
skipped with a warning. The error names the count and the first few relative paths so the
operator can fix the sidecar's ``user:``; other messages never carry file names.

Directories are copied even when empty (a bare git repo's ``refs/heads`` can be empty and
git then refuses the repo); they are listed in ``CollectResult.empty_dirs``. Excluded
directories stay out.

Ownership is not preserved; mode bits and mtimes are.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from functools import lru_cache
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
from backup_ledger.common.config import FilesSource

MAX_NAMED_UNREADABLE = 5


@lru_cache(maxsize=256)
def compile_exclude(pattern: str) -> tuple[re.Pattern[str], bool]:
    """Translate one exclude glob to ``(regex, dir_only)``; see the module docstring."""
    pat = pattern
    dir_only = pat.endswith("/") and not pat.endswith("**/")
    pat = pat.rstrip("/") if dir_only else pat
    anchored = pat.startswith("/") or "/" in pat
    pat = pat.lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("(?:/.*)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pat.find("]", i + 2)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(prefix + "".join(out)), dir_only


def is_excluded(rel: str, is_dir: bool, patterns: list[str]) -> bool:
    for p in patterns:
        rx, dir_only = compile_exclude(p)
        if dir_only and not is_dir:
            continue
        if rx.fullmatch(rel):
            return True
    return False


def _stat_sig(path: str) -> tuple[int, int]:
    """(size, mtime_ns) used to detect a file changing while it is copied."""
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns


class _Copier:
    def __init__(self, cfg: FilesSource, root: Path, dest: Path) -> None:
        self.cfg = cfg
        self.root = root
        self.dest = dest
        self.root_dev = root.stat().st_dev
        self.file_count = 0
        self.bytes = 0
        self.symlinks: list[dict[str, str]] = []
        self.changed = 0
        self.denied: list[str] = []  # relative paths that could not be read
        self.allowed_denied = 0
        self.other_fs = 0
        self.skipped_special = 0
        self.seen_dirs: set[tuple[int, int]] = set()
        self.final_dir_modes: list[tuple[Path, int]] = []

    def copy_dir(self, src: Path, dst: Path, rel: str) -> None:
        st = src.stat()
        self.seen_dirs.add((st.st_dev, st.st_ino))
        dst.mkdir(exist_ok=True)
        try:
            entries = sorted(os.scandir(src), key=lambda e: e.name)
        except PermissionError:
            self.note_denied(rel.rstrip("/"), True)
            entries = []
        for entry in entries:
            self.copy_entry(entry, dst / entry.name, f"{rel}{entry.name}")
        # Directory mode/mtime last, so a read-only source dir does not block the copy.
        os.chmod(dst, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.final_dir_modes.append((dst, stat.S_IMODE(st.st_mode)))

    def copy_entry(self, entry: os.DirEntry[str], dst: Path, rel: str) -> None:
        is_link = entry.is_symlink()
        try:
            is_dir = entry.is_dir(follow_symlinks=self.cfg.follow_symlinks)
        except OSError:
            is_dir = False
        if is_excluded(rel, is_dir, self.cfg.exclude):
            return
        if is_link and not self.cfg.follow_symlinks:
            self.symlinks.append({"path": rel, "target": os.readlink(entry.path)})
            os.symlink(os.readlink(entry.path), dst)
            return
        if is_dir:
            st = os.stat(entry.path)
            if self.cfg.one_file_system and st.st_dev != self.root_dev:
                self.other_fs += 1
                return
            if (st.st_dev, st.st_ino) in self.seen_dirs:
                return  # symlink loop
            self.copy_dir(Path(entry.path), dst, rel + "/")
            return
        try:
            st = os.stat(entry.path)
        except PermissionError:
            self.note_denied(rel, False)
            return
        except OSError:
            self.changed += 1  # broken symlink or vanished file
            return
        if not stat.S_ISREG(st.st_mode):
            self.skipped_special += 1
            return
        self.copy_file(entry.path, dst, rel)

    def note_denied(self, rel: str, is_dir: bool) -> None:
        if is_excluded(rel, is_dir, self.cfg.allow_unreadable):
            self.allowed_denied += 1
        else:
            self.denied.append(rel)

    def copy_file(self, src: str, dst: Path, rel: str) -> None:
        for attempt in (1, 2):
            try:
                before = _stat_sig(src)
                shutil.copyfile(src, dst)
                after = _stat_sig(src)
            except PermissionError:
                self.note_denied(rel, False)
                return
            except FileNotFoundError:
                self.changed += 1  # deleted while being copied
                return
            if before == after:
                break
            if attempt == 2:
                self.changed += 1
        st = os.stat(src)
        shutil.copymode(src, dst)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.file_count += 1
        self.bytes += dst.stat().st_size


class FilesPrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "files"
    config_model: ClassVar[type[FilesSource]] = FilesSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: FilesSource = config
        root = Path(cfg.path)
        if not root.is_dir():
            raise SourceError(f"files source path {cfg.path} is not a directory")
        copier = _Copier(cfg, root, staging_dir)
        copier.copy_dir(root, staging_dir, "")
        for d, mode in reversed(copier.final_dir_modes):
            os.chmod(d, mode)

        if copier.denied:
            shown = ", ".join(copier.denied[:MAX_NAMED_UNREADABLE])
            more = len(copier.denied) - MAX_NAMED_UNREADABLE
            raise SourceError(
                f"{len(copier.denied)} file(s) or director(ies) could not be read "
                f"(first: {shown}{f', and {more} more' if more > 0 else ''}); run the "
                "sidecar as a uid that can read them (compose user:), or list expected "
                "ones in allow_unreadable"
            )
        warnings: list[str] = []
        if copier.allowed_denied:
            warnings.append(
                f"{copier.allowed_denied} file(s) or director(ies) could not be read "
                "(allowed by allow_unreadable)"
            )
        if copier.changed:
            warnings.append(f"{copier.changed} file(s) changed while being copied")
        if copier.skipped_special:
            warnings.append(f"{copier.skipped_special} special file(s) skipped")
        if copier.other_fs:
            warnings.append(f"{copier.other_fs} director(ies) on other filesystems skipped")
        ctx.log.info(
            "files copy done: %d files, %d bytes, %d warnings",
            copier.file_count,
            copier.bytes,
            len(warnings),
        )
        return CollectResult(
            files=hash_tree(staging_dir),
            empty_dirs=find_empty_dirs(staging_dir),
            meta={
                "root": cfg.path,
                "excluded": list(cfg.exclude),
                "file_count": copier.file_count,
                "bytes": copier.bytes,
                "symlinks": copier.symlinks,
                "warnings_count": len(warnings),
            },
            warnings=warnings,
        )

    def restore_steps(self, meta: dict[str, Any]) -> str:
        root = meta.get("root", "<data dir>")
        return (
            "1. Stop the app.\n"
            f"2. Copy the tree from this source's directory back over {root} "
            "(or into a fresh volume), preserving modes, e.g. cp -a <source>/. <target>/.\n"
            "3. Fix ownership to the app's user, then start the app."
        )
