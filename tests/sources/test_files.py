import os
from pathlib import Path

import pytest

from backup_ledger.agent.sources import files as files_mod
from backup_ledger.agent.sources.files import FilesPrimitive, is_excluded
from backup_ledger.common.config import FilesSource


def cfg(path: Path, **kw) -> FilesSource:
    return FilesSource(name="data", type="files", path=str(path), **kw)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "logs").mkdir(parents=True)
    (root / "logs" / "a.log").write_text("log")
    (root / "sub" / "deep").mkdir(parents=True)
    (root / "sub" / "deep" / "keep.txt").write_text("keep")
    (root / "sub" / "x.db").write_text("db")
    (root / "top.txt").write_text("top")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o750)
    return root


def collect(root, staging, ctx, **kw):
    return FilesPrimitive().collect(cfg(root, **kw), staging, ctx)


def test_copies_tree_with_modes_and_mtimes(tree, staging, make_ctx):
    os.utime(tree / "top.txt", (1_000_000, 1_000_000))
    res = collect(tree, staging, make_ctx())
    assert (staging / "run.sh").stat().st_mode & 0o777 == 0o750
    assert (staging / "top.txt").stat().st_mtime == 1_000_000
    assert {f.path for f in res.files} == {
        "logs/a.log",
        "sub/deep/keep.txt",
        "sub/x.db",
        "top.txt",
        "run.sh",
    }
    assert res.meta["file_count"] == 5
    assert res.meta["bytes"] == sum(f.size for f in res.files)
    assert res.meta["warnings_count"] == 0


def test_excludes(tree, staging, make_ctx):
    res = collect(tree, staging, make_ctx(), exclude=["logs/**", "*.db"])
    paths = {f.path for f in res.files}
    assert "logs/a.log" not in paths
    assert "sub/x.db" not in paths
    assert "sub/deep/keep.txt" in paths
    assert not (staging / "logs").exists()
    assert res.meta["excluded"] == ["logs/**", "*.db"]


@pytest.mark.parametrize(
    ("pattern", "rel", "is_dir", "expected"),
    [
        ("*.db", "sub/x.db", False, True),
        ("logs/**", "logs", True, True),
        ("logs/**", "logs/a.log", False, True),
        ("logs/**", "sub/logs/a.log", False, False),
        ("**/deep/*.txt", "sub/deep/keep.txt", False, True),
        ("sub/**/keep.txt", "sub/keep.txt", False, True),
        ("sub/*.txt", "sub/deep/keep.txt", False, False),
        ("cache/", "cache", True, True),
        ("cache/", "cache", False, False),
        ("/top.txt", "top.txt", False, True),
        ("/top.txt", "sub/top.txt", False, False),
        ("file?.txt", "file1.txt", False, True),
        ("[ab].txt", "a.txt", False, True),
    ],
)
def test_exclude_semantics(pattern, rel, is_dir, expected):
    assert is_excluded(rel, is_dir, [pattern]) is expected


def test_symlinks_stored_as_links(tree, staging, make_ctx):
    (tree / "link").symlink_to("top.txt")
    res = collect(tree, staging, make_ctx())
    assert (staging / "link").is_symlink()
    assert os.readlink(staging / "link") == "top.txt"
    assert res.meta["symlinks"] == [{"path": "link", "target": "top.txt"}]
    assert "link" not in {f.path for f in res.files}


def test_follow_symlinks_copies_target(tree, staging, make_ctx):
    (tree / "link").symlink_to("top.txt")
    (tree / "dlink").symlink_to("sub")
    res = collect(tree, staging, make_ctx(), follow_symlinks=True)
    assert not (staging / "link").is_symlink()
    assert (staging / "link").read_text() == "top"
    assert (staging / "dlink" / "deep" / "keep.txt").read_text() == "keep"
    assert res.meta["symlinks"] == []


def test_follow_symlink_loop_terminates(tree, staging, make_ctx):
    (tree / "sub" / "loop").symlink_to(tree)
    collect(tree, staging, make_ctx(), follow_symlinks=True)


def test_changed_file_retried_once_then_warns(tree, staging, make_ctx, monkeypatch):
    calls: dict[str, int] = {}
    real = files_mod._stat_sig

    def flaky(path: str):
        n = calls[path] = calls.get(path, 0) + 1
        size, mtime = real(path)
        # first pass: changes between before/after; second pass: stable
        if path.endswith("top.txt") and n in (2,):
            return size + 1, mtime
        return size, mtime

    monkeypatch.setattr(files_mod, "_stat_sig", flaky)
    res = collect(tree, staging, make_ctx())
    assert res.warnings == []
    assert (staging / "top.txt").read_text() == "top"

    calls.clear()

    def always(path: str):
        n = calls[path] = calls.get(path, 0) + 1
        size, mtime = real(path)
        return (size + n, mtime) if path.endswith("top.txt") else (size, mtime)

    monkeypatch.setattr(files_mod, "_stat_sig", always)
    staging2 = staging.parent / "src2"
    staging2.mkdir()
    res = collect(tree, staging2, make_ctx())
    assert res.warnings == ["1 file(s) changed while being copied"]
    assert res.meta["warnings_count"] == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_unreadable_file_fails_the_run_naming_it(tree, staging, make_ctx):
    from backup_ledger.agent.sources.base import SourceError

    secret = tree / "sub" / "secret.txt"
    secret.write_text("x")
    secret.chmod(0)
    try:
        with pytest.raises(SourceError) as info:
            collect(tree, staging, make_ctx())
    finally:
        secret.chmod(0o600)
    msg = str(info.value)
    assert "1 file(s) or director(ies) could not be read" in msg
    assert "sub/secret.txt" in msg and "allow_unreadable" in msg and "user:" in msg


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_unreadable_directory_fails_the_run(tree, staging, make_ctx):
    from backup_ledger.agent.sources.base import SourceError

    (tree / "private").mkdir()
    (tree / "private" / "k").write_text("x")
    (tree / "private").chmod(0)
    try:
        with pytest.raises(SourceError, match="first: private"):
            collect(tree, staging, make_ctx())
    finally:
        (tree / "private").chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_allow_unreadable_skips_with_a_warning(tree, staging, make_ctx):
    (tree / "private").mkdir()
    (tree / "private" / "k").write_text("x")
    (tree / "private").chmod(0)
    secret = tree / "secret-name.txt"
    secret.write_text("x")
    secret.chmod(0)
    try:
        res = collect(tree, staging, make_ctx(), allow_unreadable=["private/**", "secret-*.txt"])
    finally:
        (tree / "private").chmod(0o700)
        secret.chmod(0o600)
    assert res.warnings == [
        "2 file(s) or director(ies) could not be read (allowed by allow_unreadable)"
    ]
    assert "secret-name" not in res.warnings[0]
    assert (staging / "top.txt").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_allow_unreadable_does_not_cover_other_paths(tree, staging, make_ctx):
    from backup_ledger.agent.sources.base import SourceError

    secret = tree / "secret.txt"
    secret.write_text("x")
    secret.chmod(0)
    try:
        with pytest.raises(SourceError):
            collect(tree, staging, make_ctx(), allow_unreadable=["other/**"])
    finally:
        secret.chmod(0o600)


def test_extra_exclude_is_folded_into_exclude(tree, staging, make_ctx):
    config = cfg(tree, exclude=["logs/**"], extra_exclude=["*.db", "logs/**"])
    assert config.exclude == ["logs/**", "*.db"]
    assert config.extra_exclude == []
    res = collect(tree, staging, make_ctx(), extra_exclude=["*.db"])
    assert "sub/x.db" not in {f.path for f in res.files}


def test_missing_root_fails(tmp_path, staging, make_ctx):
    from backup_ledger.agent.sources.base import SourceError

    with pytest.raises(SourceError):
        collect(tmp_path / "nope", staging, make_ctx())


def test_readonly_source_dir_copies(tree, staging, make_ctx):
    (tree / "sub").chmod(0o555)
    try:
        collect(tree, staging, make_ctx())
    finally:
        (tree / "sub").chmod(0o755)
    assert (staging / "sub" / "x.db").exists()
    assert (staging / "sub").stat().st_mode & 0o777 == 0o555
    (staging / "sub").chmod(0o755)  # let pytest clean up
