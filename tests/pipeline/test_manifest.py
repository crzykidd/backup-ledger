from datetime import UTC, datetime

import pytest

from backup_ledger.agent.manifest import (
    CollectedSource,
    UnsafePath,
    build_manifest,
    check_relative_path,
    content_hash,
)
from backup_ledger.agent.sources.base import CollectedFile


def src(name="data", files=None):
    files = files or [CollectedFile("a.txt", 3, "aa"), CollectedFile("b/c.txt", 5, "bb")]
    return CollectedSource(name, "files", "ok", files)


def test_hash_is_stable_and_order_independent():
    a = content_hash([src("db"), src("data")])
    b = content_hash([src("data"), src("db")])
    assert a == b and a.startswith("sha256:")
    reordered = src(files=[CollectedFile("b/c.txt", 5, "bb"), CollectedFile("a.txt", 3, "aa")])
    assert content_hash([reordered]) == content_hash([src()])


def test_one_changed_byte_changes_hash():
    base = content_hash([src()])
    assert (
        content_hash(
            [src(files=[CollectedFile("a.txt", 3, "ab"), CollectedFile("b/c.txt", 5, "bb")])]
        )
        != base
    )
    assert (
        content_hash(
            [src(files=[CollectedFile("a.txt", 4, "aa"), CollectedFile("b/c.txt", 5, "bb")])]
        )
        != base
    )
    assert content_hash([src(name="other")]) != base


def test_hash_ignores_run_id_host_time_and_meta():
    def manifest(run_id, host, when):
        return build_manifest(
            job="j",
            run_id=run_id,
            created_at=when,
            agent_version="1",
            recipe=None,
            tiers=["daily"],
            sources=[src()],
            host=host,
        )

    m1 = manifest("r1", "host-a", datetime(2026, 1, 1, tzinfo=UTC))
    m2 = manifest("r2", "host-b", datetime(2027, 6, 1, tzinfo=UTC))
    assert m1["content_hash"] == m2["content_hash"]
    assert m1["sources"][0]["files"][0]["path"] == "sources/data/a.txt"
    s = src()
    s.meta = {"server_version": "17"}
    assert content_hash([s]) == content_hash([src()])


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a/../../x", "", "a\\b"])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(UnsafePath):
        check_relative_path(bad)


def test_safe_path_accepted():
    assert check_relative_path("a/b.txt") == "a/b.txt"


def test_empty_dirs_change_the_hash_but_only_when_present():
    base = content_hash([src()])
    assert content_hash([CollectedSource("data", "files", "ok", src().files, [])]) == base
    with_dir = CollectedSource("data", "files", "ok", src().files, ["x/empty"])
    other = CollectedSource("data", "files", "ok", src().files, ["x/other"])
    assert content_hash([with_dir]) != base
    assert content_hash([with_dir]) != content_hash([other])
    assert content_hash([with_dir]) == content_hash([with_dir])


def test_manifest_lists_empty_dirs_as_tar_paths():
    s = CollectedSource("data", "files", "ok", src().files, ["z", "a/b"])
    m = build_manifest(
        job="j",
        run_id="r",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        agent_version="0",
        recipe=None,
        tiers=["daily"],
        sources=[s],
        host="h",
    )
    assert m["sources"][0]["empty_dirs"] == ["sources/data/a/b", "sources/data/z"]
