"""Bundle: tar -> zstd -> age, streamed into one local file (design §4.1 step 5, §4.3)."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess  # noqa: S404
import tarfile
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from backup_ledger.common.redaction import redact

DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
BUNDLE_SUFFIX = ".tar.zst.age"
_STDERR_LIMIT = 2000


class BundleError(Exception):
    """Building the bundle failed. The message is already redacted."""


@dataclass(frozen=True)
class BundleFile:
    arcname: str  # name inside the tar, e.g. sources/db/forgejo.sql
    path: Path  # file in staging
    size: int  # size the manifest recorded
    is_dir: bool = False  # an empty directory: mode and mtime only, no content


def bundle_basename(when: datetime, run_id: str) -> str:
    return f"{when.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}-{run_id[:8]}{BUNDLE_SUFFIX}"


def object_key(job: str, tier: str, when: datetime, run_id: str) -> str:
    """``<job>/<tier>/<YYYY>/<MM>/<YYYYMMDDTHHMMSSZ>-<run_id[:8]>.tar.zst.age`` (§4.3)."""
    utc = when.astimezone(UTC)
    return f"{job}/{tier}/{utc:%Y}/{utc:%m}/{bundle_basename(when, run_id)}"


def tool_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for ``zstd``/``age``: a PATH and nothing else, never a secret."""
    return {"PATH": environ.get("PATH") or os.environ.get("PATH") or DEFAULT_PATH, "LC_ALL": "C"}


def age_command(age: str, recipients: Sequence[str], recipients_file: str | None) -> list[str]:
    cmd = [age]
    for recipient in recipients:
        cmd += ["-r", recipient]
    if recipients_file:
        cmd += ["-R", recipients_file]
    return cmd


def _find(name: str, env: Mapping[str, str]) -> str:
    found = shutil.which(name, path=env["PATH"])
    if found is None:
        raise BundleError(f"the '{name}' binary was not found on PATH; the agent image ships it")
    return found


def _stderr_text(handle: IO[bytes], secrets: Iterable[str]) -> str:
    handle.seek(0)
    text = handle.read(_STDERR_LIMIT).decode("utf-8", errors="replace").strip()
    return redact(text, secrets)


def _write_tar(out: IO[bytes], manifest: bytes, files: Sequence[BundleFile], mtime: int) -> None:
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        info.mtime = mtime
        info.mode = 0o600
        tar.addfile(info, io.BytesIO(manifest))
        for item in files:  # caller passes them sorted
            info = tar.gettarinfo(str(item.path), item.arcname)
            if item.is_dir:
                if not info.isdir():
                    raise BundleError("a collected directory changed between hashing and bundling")
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                tar.addfile(info)
                continue
            if not info.isreg() or info.size != item.size:
                raise BundleError("a collected file changed between hashing and bundling")
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            with item.path.open("rb") as f:
                tar.addfile(info, f)


def build_bundle(
    *,
    manifest: bytes,
    files: Sequence[BundleFile],
    dest: Path,
    recipients: Sequence[str],
    recipients_file: str | None,
    environ: Mapping[str, str],
    secrets: Iterable[str] = (),
    mtime: int = 0,
) -> int:
    """Write the encrypted bundle to ``dest`` (via ``dest.part``). Returns its size in bytes.

    The manifest goes first, then ``files`` in the order given.
    """
    secrets = list(secrets)
    env = tool_env(environ)
    zstd = _find("zstd", env)
    age = _find("age", env)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    part.unlink(missing_ok=True)

    procs: list[subprocess.Popen[bytes]] = []
    with (
        tempfile.TemporaryFile() as zstd_err,
        tempfile.TemporaryFile() as age_err,
        open(part, "wb") as out,  # noqa: SIM115
    ):
        os.fchmod(out.fileno(), 0o600)
        try:
            age_proc = subprocess.Popen(  # noqa: S603
                age_command(age, recipients, recipients_file),
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=age_err,
                env=env,
            )
            procs.append(age_proc)
            assert age_proc.stdin is not None  # noqa: S101
            zstd_proc = subprocess.Popen(  # noqa: S603
                [zstd, "-q", "-T0"],
                stdin=subprocess.PIPE,
                stdout=age_proc.stdin,
                stderr=zstd_err,
                env=env,
            )
            procs.append(zstd_proc)
            age_proc.stdin.close()  # zstd now owns the only write end
            assert zstd_proc.stdin is not None  # noqa: S101
            tar_error: BaseException | None = None
            try:
                _write_tar(zstd_proc.stdin, manifest, files, mtime)
            except BrokenPipeError:
                pass  # a tool died; its return code and stderr tell why, below
            except BaseException as exc:  # noqa: BLE001
                tar_error = exc
            finally:
                with contextlib.suppress(OSError):
                    zstd_proc.stdin.close()
            if tar_error is not None:
                raise tar_error
            zstd_rc = zstd_proc.wait()
            age_rc = age_proc.wait()
        except BaseException:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            part.unlink(missing_ok=True)
            raise
        if zstd_rc != 0 or age_rc != 0:
            detail = "; ".join(
                f"{label} exited {rc}: {_stderr_text(err, secrets)}"
                for label, rc, err in (("zstd", zstd_rc, zstd_err), ("age", age_rc, age_err))
                if rc != 0
            )
            part.unlink(missing_ok=True)
            raise BundleError(f"bundling failed ({detail})")
    size = part.stat().st_size
    part.replace(dest)
    return size
