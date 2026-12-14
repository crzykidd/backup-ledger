"""Source primitive contract (design §4.2.1, "Primitive interface").

Shared by the primitives (build part 2) and the run pipeline (build part 3). Changes here
are contract changes: keep them additive.
"""

from __future__ import annotations

import hashlib
import os
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel


class SourceError(Exception):
    """A source failed.

    The message is operator-facing: one sentence, naming what failed. It must not contain
    secret values; the pipeline redacts it again before it leaves the host.
    """


@dataclass(frozen=True)
class SourceContext:
    """What the run pipeline hands every primitive.

    ``environ`` is the agent's environment, used to resolve ``*_env`` references (e.g.
    ``password_env``). A primitive reads only the names its own config lists. The
    ``command`` primitive builds the script's scrubbed environment from it and must never
    pass it through whole.
    """

    job: str
    run_id: str
    environ: Mapping[str, str]
    log: Any  # logging.Logger or LoggerAdapter, already scoped to this source
    #: The agent's persistent state directory (survives runs, unlike staging). ``None`` in
    #: unit tests; primitives that keep state fall back to a layout relative to staging.
    state_dir: Path | None = None


@dataclass(frozen=True)
class CollectedFile:
    """One collected file; ``path`` is POSIX, relative to the source's staging directory."""

    path: str
    size: int
    sha256: str  # bare lowercase hex, so the manifest feeds `sha256sum -c`


@dataclass
class CollectResult:
    files: list[CollectedFile]
    meta: dict[str, Any] = field(default_factory=dict)  # goes into the manifest
    #: Directories with nothing in them (POSIX, relative to the staging dir), shipped in the
    #: bundle with their mode and mtime and listed in the manifest. A tree restored without
    #: them can break an app (a bare git repo needs an empty ``refs/heads``). Additive:
    #: primitives that ship single files leave it empty.
    empty_dirs: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)  # reported, never fail the run
    #: Not in the manifest. Handed back to ``SourcePrimitive.commit`` after a successful
    #: run, so state is only advanced once the data is safely uploaded.
    pending: dict[str, Any] = field(default_factory=dict)


class SourcePrimitive(ABC):
    """A way of reaching data, registered under the ``backup_ledger.sources`` entry points."""

    #: The ``type:`` value this primitive handles.
    type_name: ClassVar[str]
    #: The pydantic model for its config (a member of the discriminated union).
    config_model: ClassVar[type[BaseModel]]

    @abstractmethod
    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        """Write into ``staging_dir`` (this source's own ``staging/<name>/``) and describe it.

        ``staging_dir`` exists and is empty on entry. Raise ``SourceError`` on failure; the
        pipeline treats any other exception as a failure too, with a generic message.
        """

    def commit(self, config: Any, result: CollectResult, ctx: SourceContext) -> None:  # noqa: B027
        """Optional hook, called by the pipeline after a **successful** run (``uploaded``, or
        ``unchanged``) for each source that collected. Default: nothing.

        Primitives that keep "what I shipped last" state (``dir`` with ``new_since_last``)
        must record it here from ``result.pending``, never in ``collect``, so a failed
        upload leaves the state alone and the next run ships the same data again. Raising
        is logged and ignored: it never changes the run's result.
        """

    @abstractmethod
    def restore_steps(self, meta: dict[str, Any]) -> str:
        """Steps ``restore`` prints for this source, using the real names from ``meta``."""


def sha256_file(path: Path, bufsize: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def find_empty_dirs(root: Path) -> list[str]:
    """Directories under ``root`` that hold nothing at all, sorted, relative POSIX paths.

    ``root`` itself is never listed. A directory holding only an empty directory is not
    empty (its child is listed). Symlinks are not followed.
    """
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if dirpath != str(root) and not dirnames and not filenames:
            out.append(Path(dirpath).relative_to(root).as_posix())
    return sorted(out)


def hash_tree(root: Path) -> list[CollectedFile]:
    """Hash every regular file under ``root``, sorted by relative path.

    For primitives that write files into their staging dir and then describe them.
    Symlinks are not followed and not included.
    """
    out: list[CollectedFile] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath, name)
            if p.is_symlink() or not p.is_file():
                continue
            out.append(
                CollectedFile(
                    path=p.relative_to(root).as_posix(),
                    size=p.stat().st_size,
                    sha256=sha256_file(p),
                )
            )
    out.sort(key=lambda f: f.path)
    return out
