"""Shared helpers for the source primitives: redaction, subprocesses, hardening."""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import signal
import subprocess  # noqa: S404
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO

from backup_ledger.agent.sources.base import SourceError

REDACTED = "[REDACTED]"
_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASS|CRED|AUTH", re.IGNORECASE)
_MIN_SECRET_LEN = 4
_GENERIC_PATTERNS = [
    (re.compile(r"(?i)(://)[^/\s:@]+:[^/\s@]*@"), r"\1" + REDACTED + "@"),
    (re.compile(r"AGE-SECRET-KEY-[A-Z0-9]+"), REDACTED),
    (re.compile(r"(?i)(bearer\s+)\S+"), r"\1" + REDACTED),
    (re.compile(r"(?i)(authorization:\s*)\S+(\s+\S+)?"), r"\1" + REDACTED),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD))=\S+"),
        r"\1=" + REDACTED,
    ),
]

# Deliberately fixed (design §4.2.3): scripts never inherit the agent's PATH.
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/lib/postgresql/17/bin"


def secret_values(environ: Mapping[str, str], extra_names: Sequence[str] = ()) -> list[str]:
    """Values to redact: every secret-looking variable in ``environ`` plus ``extra_names``."""
    names = {n for n in environ if _SECRET_NAME_RE.search(n)} | set(extra_names)
    return [environ[n] for n in names if len(environ.get(n, "")) >= _MIN_SECRET_LEN]


def redact(text: str, secrets: Sequence[str] = ()) -> str:
    """Replace literal secrets, then mask generic secret shapes (design §5.5)."""
    for s in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(s, REDACTED)
    for pattern, repl in _GENERIC_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def tail(text: str, max_lines: int = 20, max_bytes: int = 2048) -> str:
    """Last ``max_lines`` lines of ``text``, capped at ``max_bytes`` (keeping the end)."""
    lines = text.strip().splitlines()[-max_lines:]
    out = "\n".join(lines)
    raw = out.encode("utf-8", "replace")
    if len(raw) > max_bytes:
        out = raw[-max_bytes:].decode("utf-8", "replace")
    return out


def kill_group(pgid: int, grace: float = 10.0) -> None:
    """TERM the process group, then KILL it after ``grace`` seconds if still alive."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


class RunResult:
    def __init__(self, returncode: int, stdout: str, stderr: str, timed_out: bool) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out


_CAPTURE_TAIL_BYTES = 64 * 1024


def _read_tail(f: IO[bytes]) -> str:
    size = f.seek(0, os.SEEK_END)
    f.seek(max(0, size - _CAPTURE_TAIL_BYTES))
    return f.read().decode("utf-8", "replace")


def run_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | str | None = None,
    timeout: float | None = None,
    stdout_path: Path | None = None,
    kill_grace: float = 10.0,
) -> RunResult:
    """Run ``argv`` (no shell) in its own session; kill the whole group on timeout.

    stdin is /dev/null. Output goes to temp files rather than pipes, so a background
    child that keeps a pipe open cannot hold the run up; only the last 64 KiB of each
    stream is returned. If ``stdout_path`` is given, stdout streams there (for dumps) and
    ``RunResult.stdout`` is empty. Any process left in the group is killed on return.
    """
    with contextlib.ExitStack() as stack:
        out: IO[bytes] = (
            stack.enter_context(stdout_path.open("wb"))
            if stdout_path is not None
            else stack.enter_context(tempfile.TemporaryFile())
        )
        err = stack.enter_context(tempfile.TemporaryFile())
        try:
            proc = subprocess.Popen(  # noqa: S603
                list(argv),
                env=dict(env),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise SourceError(f"cannot run {argv[0]}: not found") from exc
        except OSError as exc:
            raise SourceError(f"cannot run {argv[0]}: {exc.strerror or exc}") from exc
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_group(proc.pid, kill_grace)
            proc.wait()
        finally:
            # Also reap stragglers that outlived a normally exiting leader.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        stdout = "" if stdout_path is not None else _read_tail(out)
        stderr = _read_tail(err)
    return RunResult(proc.returncode, stdout, stderr, timed_out)


def tool_env(extra: Mapping[str, str], path: str | None = None) -> dict[str, str]:
    """Minimal env for database client tools; never the agent's whole environment."""
    env = {"PATH": path or SAFE_PATH, "LANG": "C.UTF-8", "HOME": tempfile.gettempdir()}
    if "TZ" in os.environ:
        env["TZ"] = os.environ["TZ"]
    env.update(extra)
    return env


def failure(what: str, result: RunResult, secrets: Sequence[str]) -> SourceError:
    """A SourceError with the tool's redacted last stderr lines."""
    detail = redact(tail(result.stderr), secrets)
    msg = f"{what} failed (exit {result.returncode})"
    return SourceError(f"{msg}: {detail}" if detail else msg)


@contextlib.contextmanager
def private_tempdir(prefix: str = "bl-") -> Iterator[Path]:
    """A mode-700 temp dir that is removed afterwards."""
    with tempfile.TemporaryDirectory(prefix=prefix) as d:
        os.chmod(d, 0o700)
        yield Path(d)


_PR_SET_DUMPABLE = 4
_non_dumpable_done = False


def ensure_non_dumpable() -> bool:
    """Mark this process non-dumpable (``prctl(PR_SET_DUMPABLE, 0)``).

    Makes ``/proc/<pid>/environ`` and ``/proc/<pid>/mem`` unreadable to same-uid
    processes. Idempotent; a no-op (returns False) off Linux. Raises ``SourceError`` if
    the syscall fails on Linux, since the ``command`` scrub would not hold.
    """
    global _non_dumpable_done
    if _non_dumpable_done:
        return True
    if not sys.platform.startswith("linux"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise SourceError(f"cannot mark the agent non-dumpable: {os.strerror(err)}")
    _non_dumpable_done = True
    return True
