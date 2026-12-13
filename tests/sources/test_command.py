import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from backup_ledger.agent.sources import command as command_mod
from backup_ledger.agent.sources._util import ensure_non_dumpable
from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.command import CommandPrimitive
from backup_ledger.common.config import CommandSource


def script(tmp_path: Path, body: str, mode: int = 0o755) -> Path:
    p = tmp_path / "scripts" / "backup.sh"
    p.parent.mkdir(exist_ok=True)
    p.write_text("#!/bin/bash\n" + textwrap.dedent(body))
    p.chmod(mode)
    return p


def cfg(run: Path, **kw) -> CommandSource:
    return CommandSource(name="export", type="command", run=str(run), **kw)


def run(tmp_path, staging, ctx, body, mode=0o755, **kw):
    return CommandPrimitive().collect(cfg(script(tmp_path, body, mode), **kw), staging, ctx)


def test_success(tmp_path, staging, make_ctx):
    res = run(
        tmp_path,
        staging,
        make_ctx(),
        'echo hello > "$BL_OUTPUT_DIR/out.txt"; echo "$BL_JOB/$BL_RUN_ID" > "$BL_OUTPUT_DIR/id"\n',
        restore_notes="upload it",
    )
    assert {f.path for f in res.files} == {"out.txt", "id"}
    assert (staging / "id").read_text().strip() == "testjob/run-1"
    assert res.meta["exit_code"] == 0
    assert res.meta["restore_notes"] == "upload it"
    assert res.meta["run"].endswith("backup.sh")
    assert res.meta["duration_s"] >= 0


def test_nonzero_exit_includes_stderr_tail(tmp_path, staging, make_ctx):
    body = "for i in $(seq 1 50); do echo line$i >&2; done; exit 3\n"
    with pytest.raises(SourceError) as ei:
        run(tmp_path, staging, make_ctx(), body)
    msg = str(ei.value)
    assert "code 3" in msg
    assert "line50" in msg
    assert "line1\n" not in msg  # only the last 20 lines
    assert len(msg.encode()) < 2300


def test_empty_output_is_error(tmp_path, staging, make_ctx):
    with pytest.raises(SourceError, match="no files"):
        run(tmp_path, staging, make_ctx(), "exit 0\n")
    # directories alone do not count
    with pytest.raises(SourceError, match="no files"):
        run(tmp_path, staging, make_ctx(), 'mkdir "$BL_OUTPUT_DIR/d"\n')


def _gone(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return True
    return state == "Z"


def test_timeout_kills_grandchildren(tmp_path, staging, make_ctx, monkeypatch):
    monkeypatch.setattr(command_mod, "KILL_GRACE_S", 2.0)
    pidfile = tmp_path / "pid"
    body = f"""
        sleep 300 &
        echo $! > {pidfile}
        wait
    """
    t0 = time.monotonic()
    with pytest.raises(SourceError, match="timed out"):
        run(tmp_path, staging, make_ctx(), body, timeout=1)
    assert time.monotonic() - t0 < 15
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while not _gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(pid)


def test_background_child_does_not_hold_up_success(tmp_path, staging, make_ctx):
    body = 'sleep 300 &\necho ok > "$BL_OUTPUT_DIR/f"\n'
    t0 = time.monotonic()
    res = run(tmp_path, staging, make_ctx(), body, timeout=60)
    assert res.files
    assert time.monotonic() - t0 < 10


def test_env_is_scrubbed(tmp_path, staging, make_ctx, monkeypatch):
    monkeypatch.setenv("BL_DAILY_KEY", "from-os-environ")
    ctx = make_ctx(
        {
            "BL_DAILY_KEY": "storage-secret-value",
            "REPORT_TOKEN": "tok",
            "APP_API_KEY": "app-key-value",
            "TZ": "UTC",
        }
    )
    body = 'env > "$BL_OUTPUT_DIR/env.txt"\n'
    run(tmp_path, staging, ctx, body, env=["APP_API_KEY"])
    lines = (staging / "env.txt").read_text().splitlines()
    names = {line.split("=", 1)[0] for line in lines}
    allowed = {
        "PATH",
        "HOME",
        "LANG",
        "TZ",
        "BL_OUTPUT_DIR",
        "BL_JOB",
        "BL_RUN_ID",
        "APP_API_KEY",
    }
    assert "BL_DAILY_KEY" not in names
    assert "REPORT_TOKEN" not in names
    assert names - allowed <= {"PWD", "SHLVL", "_", "OLDPWD"}  # added by bash itself
    assert "APP_API_KEY=app-key-value" in lines
    assert "PATH=/usr/local/bin:/usr/bin:/bin:/usr/lib/postgresql/17/bin" in lines
    home = next(x for x in lines if x.startswith("HOME=")).split("=", 1)[1]
    assert not Path(home).exists()  # temp dir removed afterwards


def test_listed_env_must_be_set(tmp_path, staging, make_ctx):
    with pytest.raises(SourceError, match="APP_API_KEY"):
        run(tmp_path, staging, make_ctx(), "exit 0\n", env=["APP_API_KEY"])


def test_stderr_secret_redacted(tmp_path, staging, make_ctx):
    ctx = make_ctx({"APP_API_KEY": "s3cr3t-value-123", "OTHER_TOKEN": "tok-abcdef"})
    body = 'echo "key is $APP_API_KEY and tok-abcdef" >&2; exit 1\n'
    with pytest.raises(SourceError) as ei:
        run(tmp_path, staging, ctx, body, env=["APP_API_KEY"])
    assert "s3cr3t-value-123" not in str(ei.value)
    assert "tok-abcdef" not in str(ei.value)
    assert "[REDACTED]" in str(ei.value)


def test_writable_script_warns(tmp_path, staging, make_ctx):
    res = run(tmp_path, staging, make_ctx(), 'echo x > "$BL_OUTPUT_DIR/f"\n', mode=0o775)
    assert any("writable" in w for w in res.warnings)
    p = tmp_path / "scripts" / "backup.sh"
    p.chmod(0o755)
    s2 = staging.parent / "s2"
    s2.mkdir()
    res = CommandPrimitive().collect(cfg(p), s2, make_ctx())
    # owner-writable is still writable by the agent's uid
    assert any("writable" in w for w in res.warnings)
    p.chmod(0o555)
    s3 = staging.parent / "s3"
    s3.mkdir()
    if os.geteuid() != 0:
        res = CommandPrimitive().collect(cfg(p), s3, make_ctx())
        assert res.warnings == []


def test_missing_or_non_executable_script(tmp_path, staging, make_ctx):
    with pytest.raises(SourceError, match="does not exist"):
        CommandPrimitive().collect(cfg(tmp_path / "nope.sh"), staging, make_ctx())
    p = script(tmp_path, "exit 0\n", mode=0o644)
    with pytest.raises(SourceError, match="not executable"):
        CommandPrimitive().collect(cfg(p), staging, make_ctx())


def test_no_shell_interpretation(tmp_path, staging, make_ctx):
    # A run value is a path, not a command line: metacharacters are not interpreted.
    with pytest.raises(SourceError):
        CommandPrimitive().collect(
            CommandSource(name="x", type="command", run="/bin/true; touch /tmp/pwned"),
            staging,
            make_ctx(),
        )


def test_restore_steps():
    p = CommandPrimitive()
    assert p.restore_steps({"restore_notes": "do x"}) == "do x"
    assert "not provided" in p.restore_steps({"restore_notes": None})


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_ensure_non_dumpable_in_subprocess():
    code = (
        "from backup_ledger.agent.sources._util import ensure_non_dumpable as e\n"
        "assert e() is True and e() is True\n"
        "import ctypes\n"
        "assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0\n"  # PR_GET_DUMPABLE
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603
    assert callable(ensure_non_dumpable)
