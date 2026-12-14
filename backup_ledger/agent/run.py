"""One backup run, end to end (design §4.1)."""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import socket
import traceback
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backup_ledger.agent import upload as upload_mod
from backup_ledger.agent.bundle import (
    BundleError,
    BundleFile,
    build_bundle,
    bundle_basename,
    object_key,
)
from backup_ledger.agent.localcopies import prune_local
from backup_ledger.agent.manifest import (
    CollectedSource,
    UnsafePath,
    build_manifest,
    check_relative_path,
    content_hash,
    manifest_bytes,
    tar_name,
)
from backup_ledger.agent.sources.base import CollectResult, SourceContext, SourceError
from backup_ledger.agent.sources.registry import get_primitive
from backup_ledger.agent.tiers import (
    Decision,
    decide,
    job_timezone,
    recipients_fingerprint,
    tiers_fingerprint,
    timezone_name,
)
from backup_ledger.common.config import AgentConfig
from backup_ledger.common.redaction import redact, redact_error, secret_values
from backup_ledger.common.report import build_report, next_run_at, write_outbox
from backup_ledger.common.state import (
    AgentState,
    LastRun,
    LastUpload,
    format_ts,
    load_state,
    parse_ts,
    save_state,
)
from backup_ledger.common.version import get_version

log = logging.getLogger("backup_ledger.run")

# Free-space estimate when there is no previous run to learn from.
MIN_STAGING_BYTES = 32 * 1024**2
MIN_BUNDLE_BYTES = 8 * 1024**2


def utcnow() -> datetime:
    return datetime.now(UTC)


class RunLocked(Exception):
    """Another run holds the lock."""


class RunFailure(Exception):
    """A run step failed; the message is operator-facing (redacted before it leaves)."""


@dataclass
class RunResult:
    run_id: str
    status: str  # "uploaded" | "unchanged" | "failed"
    started_at: datetime
    ended_at: datetime
    error: str | None
    content_hash: str | None
    uploads: list[dict[str, Any]]  # [{"tier","bucket","object_key","etag","bytes"}]
    exit_code: int  # 0 uploaded/unchanged, 1 failed
    # Extra, for the report. Additive to the part 3a interface.
    sources: list[dict[str, Any]] = field(default_factory=list)
    bundle_bytes: int | None = None
    unchanged_since: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)


@contextmanager
def run_lock(state_dir: Path):
    """Non-blocking exclusive lock on ``state_dir/run.lock``."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunLocked("another run holds the lock") from None
        yield
    finally:
        os.close(fd)  # closing releases the flock


# --- pieces -------------------------------------------------------------------------


def _read_recipients_file(config: AgentConfig) -> str | None:
    path = config.encryption.recipients_file
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise RunFailure(
            f"cannot read encryption.recipients_file ({exc.strerror or 'error'})"
        ) from None


def _fingerprints(config: AgentConfig) -> tuple[str, str]:
    recipients = recipients_fingerprint(config.encryption.recipients, _read_recipients_file(config))
    tiers = tiers_fingerprint(
        {n: t.bucket for n, t in config.destination.tiers.configured().items()}
    )
    return recipients, tiers


def check_free_space(staging_root: Path, local_path: Path, state: AgentState) -> None:
    """Fail early, with a clear message, when the disks are plainly too small."""
    need_staging = max(int((state.last_staged_bytes or 0) * 1.1), MIN_STAGING_BYTES)
    last_bundle = state.last_upload.bytes if state.last_upload else 0
    need_bundle = max(int(last_bundle * 1.1), MIN_BUNDLE_BYTES)
    staging_root.mkdir(parents=True, exist_ok=True)
    local_path.mkdir(parents=True, exist_ok=True)
    same_fs = os.stat(staging_root).st_dev == os.stat(local_path).st_dev
    checks = [(staging_root, need_staging + (need_bundle if same_fs else 0), "staging")]
    if not same_fs:
        checks.append((local_path, need_bundle, "local bundle"))
    for path, needed, label in checks:
        free = shutil.disk_usage(path).free
        if free < needed:
            raise RunFailure(
                f"not enough free disk space for {label} (need about {needed // 1024**2} MiB, "
                f"have {free // 1024**2} MiB free)"
            )


def collect_sources(
    config: AgentConfig,
    staging: Path,
    run_id: str,
    environ: Mapping[str, str],
    state_dir: Path | None = None,
    results: dict[str, CollectResult] | None = None,
) -> list[CollectedSource]:
    """Collect every source. ``results`` (optional) receives each source's raw result."""
    collected: list[CollectedSource] = []
    for source in config.sources:
        sdir = staging / source.name
        sdir.mkdir(parents=True)
        ctx = SourceContext(
            job=config.job,
            run_id=run_id,
            environ=environ,
            log=logging.getLogger(f"backup_ledger.source.{source.name}"),
            state_dir=state_dir,
        )
        try:
            result = get_primitive(source.type).collect(source, sdir, ctx)
            for f in result.files:
                check_relative_path(f.path)
                target = sdir / f.path
                if not target.is_file() or target.stat().st_size != f.size:
                    raise SourceError("a collected file is missing or its size does not match")
            for d in result.empty_dirs:
                check_relative_path(d)
                if not (sdir / d).is_dir() or (sdir / d).is_symlink():
                    raise SourceError("a collected directory is missing")
            if results is not None:
                results[source.name] = result
        except SourceError as exc:
            problem = str(exc) or "failed"
        except UnsafePath as exc:
            problem = str(exc)
        except Exception as exc:  # noqa: BLE001 - any primitive failure fails the source
            log.error("source %s crashed:\n%s", source.name, traceback.format_exc())
            problem = f"failed unexpectedly ({type(exc).__name__})"
        else:
            collected.append(
                CollectedSource(
                    source.name,
                    source.type,
                    "warning" if result.warnings else "ok",
                    sorted(result.files, key=lambda f: f.path),
                    sorted(result.empty_dirs),
                    result.meta,
                    list(result.warnings),
                )
            )
            continue
        if source.optional:
            log.warning("optional source %s failed: %s", source.name, problem)
            collected.append(
                CollectedSource(source.name, source.type, "failed", warnings=[problem])
            )
        else:
            raise RunFailure(f"source {source.name}: {problem}")
    return collected


def _source_summary(sources: list[CollectedSource]) -> list[dict[str, Any]]:
    """Per-source report rows. "warning" means an optional source failed (§5.3)."""
    return [
        {
            "name": s.name,
            "type": s.type,
            "status": "warning" if s.status == "failed" else "ok",
            "bytes": s.total_bytes,
            "files": len(s.files),
        }
        for s in sources
    ]


def _unchanged_since(state: AgentState) -> dict[str, Any] | None:
    last = state.last_upload
    if last is None:
        return None
    return {
        "run_id": last.run_id,
        "uploaded_at": last.at,
        "bytes": last.bytes,
        "uploads": last.uploads,
    }


# --- the run ------------------------------------------------------------------------


def run_once(
    config: AgentConfig,
    environ: Mapping[str, str],
    *,
    state_dir: Path = Path("/state"),
    overlaps: int = 0,
    on_start: Callable[[dict[str, Any]], None] | None = None,
    now: Callable[[], datetime] = utcnow,
) -> RunResult:
    """Run one backup. Raises ``RunLocked`` if another run holds the lock."""
    with run_lock(state_dir):
        return _run_locked(config, environ, state_dir, overlaps, on_start, now)


def _run_locked(
    config: AgentConfig,
    environ: Mapping[str, str],
    state_dir: Path,
    overlaps: int,
    on_start: Callable[[dict[str, Any]], None] | None,
    now: Callable[[], datetime],
) -> RunResult:
    run_id = str(uuid.uuid4())
    started = now()
    secrets = secret_values(config, environ)
    tz = job_timezone(environ)
    tz_name = timezone_name(tz)
    state = load_state(state_dir)
    staging_root = state_dir / "staging"
    staging = staging_root / run_id
    local_path = Path(config.local.path)

    result = RunResult(run_id, "failed", started, started, None, None, [], 1)
    scheduled_next = next_run_at(config, started, tz)

    def emit_report(*, final: bool) -> None:
        # A report failure never changes the run result.
        try:
            report = build_report(
                config, result, overlaps=overlaps, next_run_at=scheduled_next, timezone=tz_name
            )
            if final:
                write_outbox(state_dir, report)
            elif on_start is not None:
                on_start(report)
        except Exception as exc:  # noqa: BLE001
            log.warning("report not written: %s", redact(str(exc), secrets))

    result.status = "running"
    if on_start is not None:
        emit_report(final=False)
    result.status = "failed"

    uploaded_tiers: dict[str, datetime] = {}
    decision: Decision | None = None
    all_uploaded = False
    staged_bytes: int | None = None
    fingerprints: tuple[str, str] | None = None
    collected_results: dict[str, CollectResult] = {}
    try:
        # Leftovers from a crashed run.
        shutil.rmtree(staging_root, ignore_errors=True)
        check_free_space(staging_root, local_path, state)
        staging.mkdir(parents=True)

        sources = collect_sources(config, staging, run_id, environ, state_dir, collected_results)
        result.sources = _source_summary(sources)
        result.warnings = [f"{s.name}: {w}" for s in sources for w in s.warnings]
        result.content_hash = content_hash(sources)
        staged_bytes = sum(s.total_bytes for s in sources)

        configured = list(config.destination.tiers.configured())
        fingerprints = recipients_fp, tiers_fp = _fingerprints(config)
        last = state.last_upload
        decision = decide(
            configured=configured,
            now=started,
            tz=tz,
            content_hash=result.content_hash,
            last_upload_hash=last.content_hash if last else None,
            last_upload_at=parse_ts(last.at) if last else None,
            tier_last_upload={t: parse_ts(v) for t, v in state.tier_last_upload.items()},
            max_upload_age=config.upload.max_upload_age,
            skip_unchanged=config.upload.skip_unchanged,
            recipients_changed=state.recipients_fp != recipients_fp,
            tiers_changed=state.tiers_fp != tiers_fp,
        )
        log.info(
            "decision: %s (%s)",
            "upload to " + ", ".join(decision.targets) if decision.upload else "unchanged",
            "; ".join(decision.reasons),
        )

        if not decision.upload:
            result.status = "unchanged"
            result.exit_code = 0
            result.unchanged_since = _unchanged_since(state)
        else:
            tier_cfgs = config.destination.tiers.configured()
            manifest = build_manifest(
                job=config.job,
                run_id=run_id,
                created_at=started,
                agent_version=get_version(),
                recipe=config.recipe,
                tiers=decision.targets,
                sources=sources,
                host=socket.gethostname(),
            )
            files = [
                BundleFile(tar_name(s.name, p), staging / s.name / p, size, is_dir=is_dir)
                for s in sorted(sources, key=lambda s: s.name)
                for p, size, is_dir in sorted(
                    [(f.path, f.size, False) for f in s.files]
                    + [(d, 0, True) for d in s.empty_dirs]
                )
            ]
            local_path.mkdir(parents=True, exist_ok=True)
            dest = local_path / bundle_basename(started, run_id)
            try:
                size = build_bundle(
                    manifest=manifest_bytes(manifest),
                    files=files,
                    dest=dest,
                    recipients=config.encryption.recipients,
                    recipients_file=config.encryption.recipients_file,
                    environ=environ,
                    secrets=secrets,
                    mtime=int(started.timestamp()),
                )
            except BundleError as exc:
                raise RunFailure(str(exc)) from None
            result.bundle_bytes = size

            failures: list[str] = []
            for tier in decision.targets:
                cfg = tier_cfgs[tier]
                key = object_key(config.job, tier, started, run_id)
                try:
                    client = upload_mod.make_client(config, tier, environ)
                    outcome = upload_mod.upload_file(
                        client,
                        tier=tier,
                        bucket=cfg.bucket,
                        key=key,
                        path=dest,
                        part_size=config.destination.multipart_part_size,
                        checksum=config.destination.checksum,
                    )
                except upload_mod.UploadError as exc:
                    log.error("%s", redact(str(exc), secrets))
                    failures.append(str(exc))
                    continue
                uploaded_tiers[tier] = now()
                result.uploads.append(
                    {
                        "tier": tier,
                        "bucket": outcome.bucket,
                        "object_key": outcome.object_key,
                        "etag": outcome.etag,
                        "bytes": outcome.bytes,
                    }
                )
            all_uploaded = not failures
            prune_local(
                local_path, config.local.keep if all_uploaded else max(config.local.keep, 1)
            )
            if failures:
                raise RunFailure("; ".join(failures))
            result.status = "uploaded"
            result.exit_code = 0

    except Exception as exc:  # noqa: BLE001 - every failure becomes a failed run
        if not isinstance(exc, RunFailure):
            log.error("run crashed:\n%s", redact(traceback.format_exc(), secrets))
            message = f"run failed unexpectedly ({type(exc).__name__})"
        else:
            message = str(exc)
        result.status = "failed"
        result.exit_code = 1
        result.error = redact_error(message, secrets)
        log.error("run %s failed: %s", run_id, result.error)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        result.ended_at = now()

    # Source state (e.g. the `dir` marker) advances only after a successful run.
    if result.status in ("uploaded", "unchanged"):
        _commit_sources(config, environ, state_dir, run_id, collected_results, secrets)

    # State, then the final report; neither can change the result.
    try:
        _update_state(state, result, uploaded_tiers, all_uploaded, staged_bytes, fingerprints)
        save_state(state_dir, state)
    except Exception as exc:  # noqa: BLE001
        log.error("could not save state: %s", redact(str(exc), secrets))
    emit_report(final=True)
    return result


def _commit_sources(
    config: AgentConfig,
    environ: Mapping[str, str],
    state_dir: Path,
    run_id: str,
    results: Mapping[str, CollectResult],
    secrets: list[str],
) -> None:
    for source in config.sources:
        collected = results.get(source.name)
        if collected is None:
            continue
        ctx = SourceContext(
            job=config.job,
            run_id=run_id,
            environ=environ,
            log=logging.getLogger(f"backup_ledger.source.{source.name}"),
            state_dir=state_dir,
        )
        try:
            get_primitive(source.type).commit(source, collected, ctx)
        except Exception as exc:  # noqa: BLE001 - never changes the run's result
            log.warning(
                "source %s: could not record state: %s", source.name, redact(str(exc), secrets)
            )


def _update_state(
    state: AgentState,
    result: RunResult,
    uploaded_tiers: Mapping[str, datetime],
    all_uploaded: bool,
    staged_bytes: int | None,
    fingerprints: tuple[str, str] | None,
) -> None:
    if staged_bytes is not None:
        state.last_staged_bytes = staged_bytes
    if result.content_hash is not None:
        if result.content_hash != state.last_content_hash:
            state.last_change_at = format_ts(result.started_at)
        state.last_content_hash = result.content_hash
    for tier, when in uploaded_tiers.items():
        state.tier_last_upload[tier] = format_ts(when)
    if result.status == "uploaded" and all_uploaded and result.content_hash and fingerprints:
        state.recipients_fp, state.tiers_fp = fingerprints
        state.last_upload = LastUpload(
            run_id=result.run_id,
            at=format_ts(result.ended_at),
            content_hash=result.content_hash,
            bytes=result.bundle_bytes or 0,
            object_keys={u["tier"]: u["object_key"] for u in result.uploads},
            uploads=[
                {"tier": u["tier"], "bucket": u["bucket"], "object_key": u["object_key"]}
                for u in result.uploads
            ],
        )
    state.last_run = LastRun(
        run_id=result.run_id,
        status=result.status,
        started_at=format_ts(result.started_at),
        ended_at=format_ts(result.ended_at),
        error=result.error,
    )
