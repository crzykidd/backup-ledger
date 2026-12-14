# ruff: noqa: S603, S607
"""Empty directories survive collect -> manifest -> bundle -> extract (issue #8)."""

import io
import os
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from backup_ledger.agent.bundle import BundleFile, build_bundle
from backup_ledger.agent.manifest import CollectedSource, build_manifest, manifest_bytes, tar_name
from backup_ledger.agent.sources.files import FilesPrimitive
from backup_ledger.common.config import FilesSource
from tests.pipeline.conftest import make_environ

NEEDS_TOOLS = pytest.mark.skipif(
    not (shutil.which("age") and shutil.which("age-keygen") and shutil.which("zstd")),
    reason="needs age, age-keygen and zstd on PATH",
)


def collect(root: Path, staging: Path, ctx, **kw):
    cfg = FilesSource(name="data", type="files", path=str(root), **kw)
    return FilesPrimitive().collect(cfg, staging, ctx)


def bundle_and_extract(tmp_path: Path, staging: Path, result) -> Path:
    """Real age + zstd round trip of one collected source, as the pipeline builds it."""
    ident = tmp_path / "id.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)
    pub = [ln for ln in ident.read_text().splitlines() if ln.startswith("# public key:")][
        0
    ].split()[-1]
    source = CollectedSource(
        "data", "files", "ok", result.files, sorted(result.empty_dirs), result.meta
    )
    manifest = build_manifest(
        job="j",
        run_id="r",
        created_at=datetime(2026, 12, 13, tzinfo=UTC),
        agent_version="0",
        recipe=None,
        tiers=["daily"],
        sources=[source],
        host="h",
    )
    files = [
        BundleFile(tar_name("data", p), staging / p, size, is_dir=is_dir)
        for p, size, is_dir in sorted(
            [(f.path, f.size, False) for f in result.files]
            + [(d, 0, True) for d in result.empty_dirs]
        )
    ]
    dest = tmp_path / "out" / "b.tar.zst.age"
    build_bundle(
        manifest=manifest_bytes(manifest),
        files=files,
        dest=dest,
        recipients=[pub],
        recipients_file=None,
        environ=make_environ(),
    )
    plain = subprocess.run(
        ["age", "-d", "-i", str(ident), str(dest)], capture_output=True, check=True
    ).stdout
    raw = subprocess.run(["zstd", "-dc"], input=plain, capture_output=True, check=True).stdout
    out = tmp_path / "restore-out"
    out.mkdir()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        tar.extractall(out, filter="tar")  # noqa: S202
    return out


def test_empty_dir_is_collected_with_mode_and_mtime(tmp_path, staging, make_ctx):
    root = tmp_path / "data"
    (root / "keep" / "empty").mkdir(parents=True)
    (root / "keep" / "f.txt").write_text("x")
    (root / "keep" / "empty").chmod(0o750)
    os.utime(root / "keep" / "empty", (1_000_000, 1_000_000))
    (root / "only-empty").mkdir()
    res = collect(root, staging, make_ctx())
    assert res.empty_dirs == ["keep/empty", "only-empty"]
    assert (staging / "keep" / "empty").stat().st_mode & 0o777 == 0o750
    assert (staging / "keep" / "empty").stat().st_mtime == 1_000_000


def test_excluded_dirs_stay_out_even_when_empty(tmp_path, staging, make_ctx):
    root = tmp_path / "data"
    (root / "log").mkdir(parents=True)
    (root / "a" / "tmp").mkdir(parents=True)
    (root / "a" / "f").write_text("x")
    res = collect(root, staging, make_ctx(), exclude=["log/**", "a/tmp/"])
    assert res.empty_dirs == []
    assert not (staging / "log").exists() and not (staging / "a" / "tmp").exists()


@NEEDS_TOOLS
def test_empty_dir_round_trips_with_mode(tmp_path, staging, make_ctx):
    root = tmp_path / "data"
    (root / "d" / "empty").mkdir(parents=True)
    (root / "d" / "f.txt").write_text("hi")
    (root / "d" / "empty").chmod(0o750)
    os.utime(root / "d" / "empty", (1_000_000, 1_000_000))
    res = collect(root, staging, make_ctx())
    out = bundle_and_extract(tmp_path, staging, res)
    restored = out / "sources" / "data" / "d" / "empty"
    assert restored.is_dir() and list(restored.iterdir()) == []
    assert restored.stat().st_mode & 0o777 == 0o750
    assert restored.stat().st_mtime == 1_000_000
    manifest = (out / "manifest.json").read_text()
    assert '"sources/data/d/empty"' in manifest


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@NEEDS_TOOLS
def test_bare_repo_with_only_packed_refs_survives(tmp_path, staging, make_ctx):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def git(*args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    bare = tmp_path / "data" / "git" / "repositories" / "alice" / "app.git"
    bare.parent.mkdir(parents=True)
    git("init", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    clone = tmp_path / "clone"
    git("clone", str(bare), str(clone), cwd=tmp_path)
    (clone / "README").write_text("hello")
    git("add", "README", cwd=clone)
    git("commit", "-m", "first", cwd=clone)
    git("push", "origin", "HEAD:main", cwd=clone)
    git("pack-refs", "--all", cwd=bare)
    for loose in (bare / "refs").rglob("*"):
        if loose.is_file():
            loose.unlink()
    assert (bare / "refs" / "heads").is_dir() and not any((bare / "refs" / "heads").iterdir())
    want = git("rev-parse", "HEAD", cwd=bare)

    res = collect(tmp_path / "data", staging, make_ctx())
    assert "git/repositories/alice/app.git/refs/heads" in res.empty_dirs
    out = bundle_and_extract(tmp_path, staging, res)
    restored = out / "sources" / "data" / "git" / "repositories" / "alice" / "app.git"
    assert git("rev-parse", "HEAD", cwd=restored) == want
    git("fsck", cwd=restored)
