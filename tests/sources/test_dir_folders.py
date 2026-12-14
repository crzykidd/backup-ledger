"""``dir`` in folder mode (``select_type: dir``): a Komodo-shaped backups root."""

import os
import stat
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from backup_ledger.agent.manifest import content_hash
from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.dir import DirPrimitive
from backup_ledger.common.config import DirSource

RUN = "????-??-??_??-??-??"


def age(path: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


def run_folder(root: Path, name: str, *, marker: str | None, marker_age: float, body="x") -> Path:
    d = root / name
    d.mkdir()
    (d / "STARTED").write_text("")
    (d / "User.gz").write_text(body)
    (d / "Stack.gz").write_text(body)
    if marker:
        (d / marker).write_text("{}")
        age(d / marker, marker_age)
    age(d, marker_age)
    return d


@pytest.fixture
def backups(tmp_path: Path) -> Path:
    """A complete run, a failed run, a newer incomplete run and a stray top-level file."""
    root = tmp_path / "backups"
    root.mkdir()
    run_folder(root, "2026-12-11_00-00-00", marker="COMPLETE", marker_age=3 * 86400)
    run_folder(root, "2026-12-12_00-00-00", marker="COMPLETE", marker_age=86400)
    failed = run_folder(root, "2026-12-12_12-00-00", marker=None, marker_age=40000)
    (failed / "Stack.gz").unlink()  # a failed run keeps only the collections that finished
    age(failed, 40000)
    run_folder(root, "2026-12-13_00-00-00", marker=None, marker_age=60)  # still running
    (root / "Stats.gz").write_text("big")
    age(root / "Stats.gz", 10)
    return root


def cfg(root: Path, **kw) -> DirSource:
    kw.setdefault("include", RUN)
    kw.setdefault("complete_marker", "COMPLETE")
    return DirSource(name="db", type="dir", path=str(root), select_type="dir", **kw)


def paths(res) -> list[str]:
    return [f.path for f in res.files]


def test_picks_newest_complete_folder(backups, staging, make_ctx):
    res = DirPrimitive().collect(cfg(backups), staging, make_ctx())
    assert paths(res) == [
        "2026-12-12_00-00-00/COMPLETE",
        "2026-12-12_00-00-00/STARTED",
        "2026-12-12_00-00-00/Stack.gz",
        "2026-12-12_00-00-00/User.gz",
    ]
    assert res.meta["folders"] == ["2026-12-12_00-00-00"]
    assert res.meta["select_type"] == "dir"
    assert "Stats.gz" not in " ".join(paths(res))


def test_without_a_marker_the_newest_folder_wins(backups, staging, make_ctx):
    res = DirPrimitive().collect(cfg(backups, complete_marker=None, min_age=0), staging, make_ctx())
    assert res.meta["folders"] == ["2026-12-13_00-00-00"]


def test_top_level_files_are_never_candidates(tmp_path, staging, make_ctx):
    root = tmp_path / "b"
    root.mkdir()
    (root / "2026-12-13_00-00-00").write_text("a file named like a run")
    age(root / "2026-12-13_00-00-00", 1000)
    with pytest.raises(SourceError, match="no .*folder matching"):
        DirPrimitive().collect(cfg(root, complete_marker=None), staging, make_ctx())


def test_min_age_applies_to_the_marker_mtime(backups, staging, make_ctx):
    # The marker of the newest complete run was written 1 day ago: a 2 day min_age
    # skips it and falls back to the one before.
    res = DirPrimitive().collect(cfg(backups, min_age=2 * 86400), staging, make_ctx())
    assert res.meta["folders"] == ["2026-12-11_00-00-00"]
    with pytest.raises(SourceError, match="older than min_age"):
        DirPrimitive().collect(cfg(backups, min_age=4 * 86400), staging.parent / "x", make_ctx())


def test_young_marker_blocks_even_when_the_folder_is_old(tmp_path, staging, make_ctx):
    root = tmp_path / "b"
    root.mkdir()
    d = run_folder(root, "2026-12-13_00-00-00", marker="COMPLETE", marker_age=5)
    age(d, 9999)
    with pytest.raises(SourceError, match="older than min_age"):
        DirPrimitive().collect(cfg(root, min_age=120), staging, make_ctx())


def test_max_age_fails_with_a_clear_message(backups, staging, make_ctx):
    # newest complete run is a day old
    DirPrimitive().collect(cfg(backups, max_age=36 * 3600), staging, make_ctx())
    with pytest.raises(SourceError, match=r"max_age 12h.*own backup has not run"):
        DirPrimitive().collect(cfg(backups, max_age=12 * 3600), staging.parent / "x", make_ctx())


def test_no_complete_folder_names_the_incomplete_ones(tmp_path, staging, make_ctx):
    root = tmp_path / "b"
    root.mkdir()
    run_folder(root, "2026-12-13_00-00-00", marker=None, marker_age=1000)
    with pytest.raises(SourceError, match=r"no complete folder.*1 without COMPLETE"):
        DirPrimitive().collect(cfg(root), staging, make_ctx())


def test_max_age_also_works_for_files(tmp_path, staging, make_ctx):
    root = tmp_path / "f"
    root.mkdir()
    (root / "a.tar").write_text("x")
    age(root / "a.tar", 7200)
    c = DirSource(name="d", type="dir", path=str(root), include="*.tar", max_age=3600)
    with pytest.raises(SourceError, match="max_age 1h"):
        DirPrimitive().collect(c, staging, make_ctx())


def test_new_since_last_ships_each_new_complete_folder(backups, staging, make_ctx):
    c = cfg(backups, select="new_since_last")
    prim = DirPrimitive()
    first = prim.collect(c, staging, make_ctx())
    assert first.meta["folders"] == ["2026-12-12_00-00-00"]  # first run: newest only
    prim.commit(c, first, make_ctx())

    s2 = staging.parent / "s2"
    s2.mkdir()
    with pytest.raises(SourceError, match="no new folder"):
        prim.collect(c, s2, make_ctx())

    # the running backup finishes: its marker appears, and it is the only new folder
    done = backups / "2026-12-13_00-00-00"
    (done / "COMPLETE").write_text("{}")
    age(done / "COMPLETE", 300)
    s3 = staging.parent / "s3"
    s3.mkdir()
    again = prim.collect(c, s3, make_ctx())
    assert again.meta["folders"] == ["2026-12-13_00-00-00"]


def test_unchanged_folder_hashes_the_same(backups, staging, make_ctx):
    from backup_ledger.agent.manifest import CollectedSource

    def digest(stage: Path) -> str:
        stage.mkdir(exist_ok=True)
        res = DirPrimitive().collect(cfg(backups), stage, make_ctx())
        return content_hash(
            [
                CollectedSource(
                    name="db", type="dir", status="ok", files=res.files, empty_dirs=res.empty_dirs
                )
            ]
        )

    first = digest(staging.parent / "a")
    assert digest(staging.parent / "b") == first
    # a new complete run changes the folder name and content, so it is not skipped
    new = run_folder(backups, "2026-12-13_01-00-00", marker="COMPLETE", marker_age=300, body="y")
    assert new.is_dir()
    assert digest(staging.parent / "c") != first


def test_empty_subdirectories_are_kept(backups, staging, make_ctx):
    run = backups / "2026-12-12_00-00-00"
    (run / "extra" / "empty").mkdir(parents=True)
    age(run / "COMPLETE", 86400)
    res = DirPrimitive().collect(cfg(backups), staging, make_ctx())
    assert res.empty_dirs == ["2026-12-12_00-00-00/extra/empty"]
    assert (staging / "2026-12-12_00-00-00" / "extra" / "empty").is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_unreadable_file_fails_the_source(backups, staging, make_ctx):
    bad = backups / "2026-12-12_00-00-00" / "User.gz"
    bad.chmod(0)
    try:
        with pytest.raises(SourceError, match=r"could not be read.*User\.gz"):
            DirPrimitive().collect(cfg(backups), staging, make_ctx())
    finally:
        bad.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_never_modifies_source(backups, staging, make_ctx):
    before = sorted(p.relative_to(backups).as_posix() for p in backups.rglob("*"))
    DirPrimitive().collect(cfg(backups), staging, make_ctx())
    assert sorted(p.relative_to(backups).as_posix() for p in backups.rglob("*")) == before


def test_restore_steps_name_the_folder():
    steps = DirPrimitive().restore_steps({"folders": ["2026-12-12_00-00-00"]})
    assert "2026-12-12_00-00-00/" in steps


def test_marker_needs_folder_mode():
    with pytest.raises(ValidationError, match="select_type: dir"):
        DirSource(name="d", type="dir", path="/x", complete_marker="COMPLETE")
    with pytest.raises(ValidationError, match="file name"):
        DirSource(name="d", type="dir", path="/x", select_type="dir", complete_marker="a/b")
