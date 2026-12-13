# ruff: noqa: S603, S607
import io
import json
import shutil
import subprocess
import tarfile
from datetime import UTC, datetime

import pytest

from backup_ledger.agent.bundle import (
    BundleError,
    BundleFile,
    build_bundle,
    bundle_basename,
    object_key,
)
from backup_ledger.agent.localcopies import prune_local
from tests.pipeline.conftest import make_environ

WHEN = datetime(2026, 12, 14, 3, 0, 12, tzinfo=UTC)
RID = "6f1c2c8e-aaaa-bbbb-cccc-111122223333"


def test_object_key_and_basename():
    assert bundle_basename(WHEN, RID) == "20261214T030012Z-6f1c2c8e.tar.zst.age"
    assert (
        object_key("forgejo", "daily", WHEN, RID)
        == "forgejo/daily/2026/12/20261214T030012Z-6f1c2c8e.tar.zst.age"
    )


def sample(tmp_path):
    f = tmp_path / "stage" / "data" / "a.txt"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"hello")
    return [BundleFile("sources/data/a.txt", f, 5)]


def decode_fake(path):
    """The fake age passes through, so undo zstd and read the tar."""
    raw = subprocess.run(["zstd", "-dc", str(path)], capture_output=True, check=True).stdout  # noqa: S603,S607
    return tarfile.open(fileobj=io.BytesIO(raw), mode="r:")


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd not installed")
def test_tar_layout_with_fake_age(tmp_path, fake_bin):
    dest = tmp_path / "out" / "b.tar.zst.age"
    size = build_bundle(
        manifest=b'{"format": 1}',
        files=sample(tmp_path),
        dest=dest,
        recipients=["age1xyz", "age1abc"],
        recipients_file="/r.txt",
        environ=make_environ(fake_bin),
    )
    assert dest.stat().st_size == size and not dest.with_name(dest.name + ".part").exists()
    assert oct(dest.stat().st_mode & 0o777) == "0o600"
    with decode_fake(dest) as tar:
        names = [m.name for m in tar.getmembers()]
        assert names == ["manifest.json", "sources/data/a.txt"]
        for m in tar.getmembers():
            assert (m.uid, m.gid, m.uname, m.gname) == (0, 0, "", "")
        assert tar.extractfile("sources/data/a.txt").read() == b"hello"
    args = (fake_bin / "age.args").read_text().split()
    assert args == ["-r", "age1xyz", "-r", "age1abc", "-R", "/r.txt"]


def test_failing_age_reports_redacted_stderr_and_leaves_no_part(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    bad = bindir / "age"
    bad.write_text(
        "#!/bin/sh\ncat >/dev/null\necho 'bad recipient password=hunter2x' >&2\nexit 3\n"
    )
    bad.chmod(0o755)
    dest = tmp_path / "out" / "b.tar.zst.age"
    with pytest.raises(BundleError) as err:
        build_bundle(
            manifest=b"{}",
            files=sample(tmp_path),
            dest=dest,
            recipients=["age1x"],
            recipients_file=None,
            environ=make_environ(bindir),
            secrets=["hunter2x"],
        )
    assert "age exited 3" in str(err.value) and "hunter2x" not in str(err.value)
    assert list(dest.parent.iterdir()) == []


def test_size_mismatch_fails(tmp_path, fake_bin):
    files = sample(tmp_path)
    files[0] = BundleFile(files[0].arcname, files[0].path, 99)
    with pytest.raises(BundleError, match="changed"):
        build_bundle(
            manifest=b"{}",
            files=files,
            dest=tmp_path / "o" / "b.tar.zst.age",
            recipients=["age1x"],
            recipients_file=None,
            environ=make_environ(fake_bin),
        )


def test_missing_binary(tmp_path):
    with pytest.raises(BundleError, match="binary was not found"):
        build_bundle(
            manifest=b"{}",
            files=[],
            dest=tmp_path / "b.tar.zst.age",
            recipients=["age1x"],
            recipients_file=None,
            environ={"PATH": str(tmp_path)},
        )


@pytest.mark.skipif(
    not (shutil.which("age") and shutil.which("age-keygen") and shutil.which("zstd")),
    reason="needs age, age-keygen and zstd on PATH",
)
def test_real_age_and_zstd_round_trip(tmp_path):
    ident = tmp_path / "id.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)  # noqa: S603,S607
    pub = [ln for ln in ident.read_text().splitlines() if ln.startswith("# public key:")][
        0
    ].split()[-1]
    dest = tmp_path / "out" / "b.tar.zst.age"
    manifest = json.dumps({"format": 1, "job": "j"}).encode()
    environ = make_environ()
    build_bundle(
        manifest=manifest,
        files=sample(tmp_path),
        dest=dest,
        recipients=[pub],
        recipients_file=None,
        environ=environ,
    )
    plain = subprocess.run(  # noqa: S603
        ["age", "-d", "-i", str(ident), str(dest)],
        capture_output=True,
        check=True,  # noqa: S607
    ).stdout
    raw = subprocess.run(["zstd", "-dc"], input=plain, capture_output=True, check=True).stdout  # noqa: S603,S607
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        assert tar.extractfile("manifest.json").read() == manifest
        assert tar.extractfile("sources/data/a.txt").read() == b"hello"


def test_prune_local_keeps_newest(tmp_path):
    names = [f"2026120{i}T000000Z-aaaaaaaa.tar.zst.age" for i in range(1, 6)]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "stray.tar.zst.age.part").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("keep me")
    deleted = prune_local(tmp_path, 2)
    assert sorted(p.name for p in deleted) == names[:3]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([*names[3:], "notes.txt"])
    prune_local(tmp_path, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["notes.txt"]
