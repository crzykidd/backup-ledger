import json
import os
import time
from pathlib import Path

import pytest

from backup_ledger.agent.sources.base import SourceError
from backup_ledger.agent.sources.dir import DirPrimitive
from backup_ledger.common.config import DirSource


def make(root: Path, name: str, age_s: float, content: str = "x") -> Path:
    p = root / name
    p.write_text(content)
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def cfg(root: Path, **kw) -> DirSource:
    return DirSource(name="ha", type="dir", path=str(root), **kw)


@pytest.fixture
def src(tmp_path: Path) -> Path:
    d = tmp_path / "backups"
    d.mkdir()
    return d


def test_newest_wins_and_min_age_respected(src, staging, make_ctx):
    make(src, "a.tar", 1000)
    make(src, "b.tar", 500)
    make(src, "c.tar", 10)  # too young
    res = DirPrimitive().collect(cfg(src, include="*.tar", min_age=120), staging, make_ctx())
    assert [f.path for f in res.files] == ["b.tar"]
    assert res.meta["selected"] == 1
    assert abs(res.meta["newest_mtime"] - (time.time() - 500)) < 5


def test_include_glob_and_non_recursive(src, staging, make_ctx):
    make(src, "a.txt", 1000)
    (src / "sub").mkdir()
    make(src / "sub", "z.tar", 1000)
    make(src, "b.tar", 2000)
    res = DirPrimitive().collect(cfg(src, include="*.tar"), staging, make_ctx())
    assert [f.path for f in res.files] == ["b.tar"]


def test_nothing_eligible_errors(src, staging, make_ctx):
    make(src, "a.tar", 5)
    with pytest.raises(SourceError, match=r"no file matching \*\.tar older than min_age"):
        DirPrimitive().collect(cfg(src, include="*.tar"), staging, make_ctx())


def test_new_since_last_marker(src, staging, make_ctx, tmp_path):
    make(src, "a.tar", 3000)
    make(src, "b.tar", 2000)
    c = cfg(src, select="new_since_last")
    prim = DirPrimitive()
    marker = staging.parent.parent / "source-state" / "ha.json"

    # first run: no marker, ships only the newest and records it
    res = prim.collect(c, staging, make_ctx())
    assert [f.path for f in res.files] == ["b.tar"]
    assert not marker.exists()  # collect alone never advances the marker
    prim.commit(c, res, make_ctx())
    assert json.loads(marker.read_text())["last_mtime_ns"] > 0

    # nothing new
    s2 = staging.parent / "s2"
    s2.mkdir()
    with pytest.raises(SourceError, match="no new file"):
        prim.collect(c, s2, make_ctx())

    # two new files: both ship
    make(src, "c.tar", 1500)
    make(src, "d.tar", 1000)
    s3 = staging.parent / "s3"
    s3.mkdir()
    res = prim.collect(c, s3, make_ctx())
    assert [f.path for f in res.files] == ["c.tar", "d.tar"]
    assert res.meta["selected"] == 2

    # an uncommitted collect (a failed upload) leaves the marker, so the same files re-ship
    s4 = staging.parent / "s4"
    s4.mkdir()
    again = prim.collect(c, s4, make_ctx())
    assert [f.path for f in again.files] == ["c.tar", "d.tar"]


def test_never_modifies_source(src, staging, make_ctx):
    p = make(src, "a.tar", 1000, "data")
    before = (p.stat().st_mtime_ns, p.read_text())
    DirPrimitive().collect(cfg(src, select="new_since_last"), staging, make_ctx())
    assert p.exists()
    assert (p.stat().st_mtime_ns, p.read_text()) == before
    assert sorted(x.name for x in src.iterdir()) == ["a.tar"]


def test_restore_steps_mentions_app_restore():
    assert "restore" in DirPrimitive().restore_steps({})
