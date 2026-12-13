"""``sqlite`` primitive: online backup with the SQLite backup API (design §4.2.1)."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

from backup_ledger.agent.sources.base import (
    CollectResult,
    SourceContext,
    SourceError,
    SourcePrimitive,
    hash_tree,
)
from backup_ledger.common.config import SqliteSource

_RO_HINT = (
    "the mount must allow SQLite to create its -wal and -shm lock files next to the "
    "database (a read-only mount can fail for WAL databases)"
)


class SqlitePrimitive(SourcePrimitive):
    type_name: ClassVar[str] = "sqlite"
    config_model: ClassVar[type[SqliteSource]] = SqliteSource

    def collect(self, config: Any, staging_dir: Path, ctx: SourceContext) -> CollectResult:
        cfg: SqliteSource = config
        src_path = Path(cfg.path)
        if not src_path.is_file():
            raise SourceError(f"SQLite database not found at {cfg.path}")
        dest = staging_dir / src_path.name
        timeout_ms = int(cfg.busy_timeout * 1000)

        uri = f"file:{quote(str(src_path))}?mode=ro"
        try:
            src = sqlite3.connect(uri, uri=True, timeout=cfg.busy_timeout)
        except sqlite3.Error as exc:
            raise SourceError(f"cannot open {cfg.path} read-only ({exc}); {_RO_HINT}") from exc
        try:
            src.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
                # The copy inherits WAL mode; make it a single self-contained file.
                dst.execute("PRAGMA journal_mode = DELETE")
                dst.commit()
                check = dst.execute("PRAGMA integrity_check").fetchall()
                page_count = dst.execute("PRAGMA page_count").fetchone()[0]
            finally:
                dst.close()
            sqlite_version = src.execute("SELECT sqlite_version()").fetchone()[0]
        except sqlite3.OperationalError as exc:
            raise SourceError(f"SQLite backup of {cfg.path} failed ({exc}); {_RO_HINT}") from exc
        except sqlite3.Error as exc:
            raise SourceError(f"SQLite backup of {cfg.path} failed ({exc})") from exc
        finally:
            src.close()

        result = [row[0] for row in check]
        if result != ["ok"]:
            raise SourceError(
                f"integrity_check on the copy of {src_path.name} failed: " + "; ".join(result[:3])
            )
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                Path(f"{dest}{suffix}").unlink()

        files = hash_tree(staging_dir)
        ctx.log.info("sqlite backup done: %d bytes, %d pages", dest.stat().st_size, page_count)
        return CollectResult(
            files=files,
            meta={
                "source_path": cfg.path,
                "sqlite_version": sqlite_version,
                "page_count": page_count,
                "file": dest.name,
            },
        )

    def restore_steps(self, meta: dict[str, Any]) -> str:
        name = meta.get("file", "<database file>")
        target = meta.get("source_path", "<original path>")
        return (
            "1. Stop the app.\n"
            f"2. Replace {target} with {name}; remove any stale {name}-wal and {name}-shm "
            "next to it.\n"
            "3. Fix ownership to the app's user, then start the app."
        )
