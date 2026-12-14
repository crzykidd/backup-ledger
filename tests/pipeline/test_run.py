# ruff: noqa: S603, S607
import fcntl
import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from backup_ledger.agent import run as run_mod
from backup_ledger.agent import upload
from backup_ledger.agent.run import RunLocked, run_once
from backup_ledger.common.config import DirSource
from backup_ledger.common.report import outbox_dir
from backup_ledger.common.state import load_state
from tests.pipeline.conftest import MIB, make_config, make_environ

ALLOWED_OPS = {
    "PutObject",
    "CreateMultipartUpload",
    "UploadPart",
    "CompleteMultipartUpload",
    "AbortMultipartUpload",
}


@pytest.fixture
def world(tmp_path, fake_bin, monkeypatch):
    """moto S3 with every tier bucket, a recording client factory and a source dir."""
    ops: list[str] = []
    real = upload.make_client

    def recording(config, tier, environ):
        client = real(config, tier, environ)
        client.meta.events.register("before-call.s3.*", lambda model, **_: ops.append(model.name))
        return client

    monkeypatch.setattr(upload, "make_client", recording)
    with mock_aws():
        admin = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b"
        )
        for t in ("frequent", "daily", "weekly", "long"):
            admin.create_bucket(Bucket=f"backups-test-{t}")
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_text("one")
        yield type(
            "W",
            (),
            {
                "admin": admin,
                "ops": ops,
                "src": src,
                "tmp": tmp_path,
                "state": tmp_path / "state",
                "environ": make_environ(fake_bin),
            },
        )


def keys(world, tier):
    resp = world.admin.list_objects_v2(Bucket=f"backups-test-{tier}")
    return [o["Key"] for o in resp.get("Contents", [])]


def go(world, config, clock, **kw):
    return run_once(config, world.environ, state_dir=world.state, now=clock, **kw)


def test_upload_unchanged_changed_and_due(world, clock):
    cfg = make_config(world.tmp)
    r1 = go(world, cfg, clock)
    assert r1.status == "uploaded" and r1.exit_code == 0 and r1.error is None
    assert sorted(u["tier"] for u in r1.uploads) == ["daily", "weekly"]
    assert len(keys(world, "daily")) == 1 and len(keys(world, "weekly")) == 1
    st = load_state(world.state)
    assert st.last_upload.content_hash == r1.content_hash
    assert set(st.tier_last_upload) == {"daily", "weekly"}
    assert st.last_change_at == "2026-12-14T03:00:00Z"

    clock.t += timedelta(hours=1)
    r2 = go(world, cfg, clock)
    assert r2.status == "unchanged" and r2.uploads == [] and r2.content_hash == r1.content_hash
    assert r2.unchanged_since["run_id"] == r1.run_id
    assert len(keys(world, "daily")) == 1
    report = json.loads((outbox_dir(world.state) / f"{r2.run_id}.json").read_text())
    assert report["status"] == "unchanged" and report["bundle"] is None
    assert report["unchanged_since"]["uploads"][0]["tier"] in {"daily", "weekly"}
    assert load_state(world.state).last_change_at == "2026-12-14T03:00:00Z"

    (world.src / "a.txt").write_text("two")
    clock.t += timedelta(hours=1)
    r3 = go(world, cfg, clock)
    assert r3.status == "uploaded" and [u["tier"] for u in r3.uploads] == ["daily"]
    assert r3.content_hash != r1.content_hash
    assert len(keys(world, "daily")) == 2 and len(keys(world, "weekly")) == 1
    assert load_state(world.state).last_change_at == "2026-12-14T05:00:00Z"

    clock.t = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)  # Tuesday, same ISO week: daily due
    r4 = go(world, cfg, clock)
    assert r4.status == "uploaded" and [u["tier"] for u in r4.uploads] == ["daily"]

    clock.t = datetime(2026, 12, 21, 3, 0, tzinfo=UTC)  # next Monday: weekly due too
    r5 = go(world, cfg, clock)
    assert r5.status == "uploaded" and sorted(u["tier"] for u in r5.uploads) == ["daily", "weekly"]
    assert len(keys(world, "weekly")) == 2

    assert set(world.ops) <= ALLOWED_OPS, "the agent must never list, head or get"


def test_timezone_sets_the_period(world, clock):
    cfg = make_config(world.tmp)
    world.environ["TZ"] = "America/New_York"
    clock.t = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)  # Sunday 23:30 in New York
    assert go(world, cfg, clock).status == "uploaded"
    clock.t = datetime(2026, 12, 14, 5, 10, tzinfo=UTC)  # Monday 00:10 there: day + week turned
    r = go(world, cfg, clock)
    assert r.status == "uploaded" and sorted(u["tier"] for u in r.uploads) == ["daily", "weekly"]


def test_skip_unchanged_false_always_uploads(world, clock):
    cfg = make_config(world.tmp, upload={"skip_unchanged": False, "max_upload_age": "30d"})
    go(world, cfg, clock)
    clock.t += timedelta(minutes=5)
    assert go(world, cfg, clock).status == "uploaded"


def test_recipient_change_forces_upload(world, clock):
    go(world, make_config(world.tmp), clock)
    clock.t += timedelta(hours=1)
    other = make_config(world.tmp, encryption={"recipients": ["age1" + "z" * 20]})
    assert go(world, other, clock).status == "uploaded"


def test_new_tier_forces_upload(world, clock):
    go(world, make_config(world.tmp), clock)
    clock.t += timedelta(hours=1)
    r = go(world, make_config(world.tmp, tiers=("frequent", "daily", "weekly")), clock)
    assert r.status == "uploaded" and "frequent" in [u["tier"] for u in r.uploads]


def test_lost_state_uploads_everywhere(world, clock):
    cfg = make_config(world.tmp)
    go(world, cfg, clock)
    (world.state / "state.json").write_text("{not json")
    clock.t += timedelta(hours=1)
    r = go(world, cfg, clock)
    assert r.status == "uploaded" and sorted(u["tier"] for u in r.uploads) == ["daily", "weekly"]


def test_local_keep_prunes_local_files_only(world, clock):
    cfg = make_config(world.tmp)  # keep: 2
    for i in range(4):
        (world.src / "a.txt").write_text(f"v{i}")
        go(world, cfg, clock)
        clock.t += timedelta(hours=1)
    local = sorted(p.name for p in Path(cfg.local.path).iterdir())
    assert len(local) == 2
    assert len(keys(world, "daily")) == 4  # nothing remote was touched


def test_keep_zero_deletes_after_upload(world, clock):
    cfg = make_config(world.tmp, local={"path": str(world.tmp / "bundles"), "keep": 0})
    assert go(world, cfg, clock).status == "uploaded"
    assert list(Path(cfg.local.path).iterdir()) == []


def test_multipart_end_to_end(world, clock):
    (world.src / "big.bin").write_bytes(os.urandom(6 * MIB))
    r = go(world, make_config(world.tmp), clock)
    assert r.status == "uploaded" and r.bundle_bytes > 5 * MIB
    assert "UploadPart" in world.ops


def test_one_tier_fails_run_fails_and_tier_stays_due(world, clock, monkeypatch):
    cfg = make_config(world.tmp)
    world.admin.delete_bucket(Bucket="backups-test-weekly")  # weekly uploads now fail
    r1 = go(world, cfg, clock)
    assert r1.status == "failed" and r1.exit_code == 1
    assert "tier weekly" in r1.error and "NoSuchBucket" in r1.error
    assert [u["tier"] for u in r1.uploads] == ["daily"]
    st = load_state(world.state)
    assert set(st.tier_last_upload) == {"daily"} and st.last_upload is None
    assert st.last_run.status == "failed"
    report = json.loads((outbox_dir(world.state) / f"{r1.run_id}.json").read_text())
    assert report["status"] == "failed" and report["error"]

    world.admin.create_bucket(Bucket="backups-test-weekly")
    clock.t += timedelta(hours=1)
    r2 = go(world, cfg, clock)  # content unchanged, but weekly is still due
    assert r2.status == "uploaded" and sorted(u["tier"] for u in r2.uploads) == ["daily", "weekly"]
    assert len(keys(world, "weekly")) == 1


def test_outbox_report_shape_and_mode(world, clock):
    started = []
    r = go(
        world,
        make_config(world.tmp, schedule="0 3 * * *", recipe="demo-recipe"),
        clock,
        overlaps=2,
        on_start=started.append,
    )
    path = outbox_dir(world.state) / f"{r.run_id}.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    report = json.loads(path.read_text())
    assert set(report) == {
        "api_revision",
        "job",
        "run_id",
        "status",
        "host",
        "agent_version",
        "recipe",
        "started_at",
        "ended_at",
        "schedule",
        "timezone",
        "next_run_at",
        "tiers",
        "upload",
        "overlaps",
        "content_hash",
        "sources",
        "bundle",
        "unchanged_since",
        "error",
    }
    assert (
        report["status"] == "uploaded"
        and report["job"] == "demo"
        and report["recipe"] == "demo-recipe"
    )
    assert report["tiers"] == ["daily", "weekly"] and report["overlaps"] == 2
    assert report["upload"] == {"skip_unchanged": True, "max_upload_age": "30d"}
    assert report["next_run_at"] == "2026-12-15T03:00:00Z" and report["timezone"] == "UTC"
    assert report["sources"] == [
        {"name": "data", "type": "files", "status": "ok", "bytes": 3, "files": 1}
    ]
    assert report["bundle"]["bytes"] == r.bundle_bytes
    assert {u["tier"] for u in report["bundle"]["uploads"]} == {"daily", "weekly"}
    for u in report["bundle"]["uploads"]:
        assert set(u) == {"tier", "bucket", "object_key", "etag"}
        assert u["object_key"].startswith(
            f"demo/{u['tier']}/2026/12/20261214T030000Z-{r.run_id[:8]}"
        )
    assert report["unchanged_since"] is None and report["error"] is None
    # on_start got a running report that was not queued.
    assert (
        len(started) == 1 and started[0]["status"] == "running" and started[0]["ended_at"] is None
    )
    assert len(list(outbox_dir(world.state).iterdir())) == 1


def test_on_start_exception_is_ignored(world, clock):
    def boom(report):
        raise RuntimeError("server down")

    assert go(world, make_config(world.tmp), clock, on_start=boom).status == "uploaded"


def test_report_failure_never_changes_result(world, clock, monkeypatch):
    monkeypatch.setattr(
        run_mod, "write_outbox", lambda *a, **k: (_ for _ in ()).throw(OSError("full"))
    )
    assert go(world, make_config(world.tmp), clock).status == "uploaded"


def test_locked_raises_runlocked(world, clock):
    world.state.mkdir()
    fd = os.open(world.state / "run.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(RunLocked):
            go(world, make_config(world.tmp), clock)
    finally:
        os.close(fd)
    assert go(world, make_config(world.tmp), clock).status == "uploaded"  # lock released


def test_failed_source_cleans_staging_and_uploads_nothing(world, clock):
    (world.src / "BOOM").write_text("x")
    r = go(world, make_config(world.tmp), clock)
    assert r.status == "failed" and "source data: the fake source was told to fail" in r.error
    assert not (world.state / "staging").exists() or list((world.state / "staging").iterdir()) == []
    assert keys(world, "daily") == [] and world.ops == []
    st = load_state(world.state)
    assert st.last_run.status == "failed" and st.last_upload is None


def test_stale_staging_from_a_crash_is_cleaned(world, clock):
    stale = world.state / "staging" / "old-run" / "x"
    stale.mkdir(parents=True)
    go(world, make_config(world.tmp), clock)
    assert not stale.exists()


def test_optional_source_failure_is_a_warning(world, clock):
    (world.tmp / "src2").mkdir()
    (world.tmp / "src2" / "BOOM").write_text("x")
    cfg = make_config(
        world.tmp,
        sources=[
            {"name": "data", "type": "files", "path": str(world.src)},
            {"name": "extra", "type": "files", "path": str(world.tmp / "src2"), "optional": True},
        ],
    )
    r = go(world, cfg, clock)
    assert r.status == "uploaded"
    report = json.loads((outbox_dir(world.state) / f"{r.run_id}.json").read_text())
    assert [s["status"] for s in report["sources"]] == ["ok", "warning"]
    assert "extra" in report["error"]


def test_errors_are_redacted(world, clock, monkeypatch):
    secret = world.environ["BL_DAILY_KEY"]

    def leaky(config, tier, environ):
        raise upload.UploadError(f"tier {tier}: boom {secret} postgres://u:pw@h/db")

    monkeypatch.setattr(upload, "make_client", leaky)
    r = go(world, make_config(world.tmp), clock)
    assert r.status == "failed" and secret not in r.error and "u:pw" not in r.error
    assert secret not in (outbox_dir(world.state) / f"{r.run_id}.json").read_text()


def test_not_enough_disk_space(world, clock, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(100, 99, 1))
    r = go(world, make_config(world.tmp), clock)
    assert r.status == "failed" and "not enough free disk space" in r.error


def test_bundle_contents_decode_to_manifest(world, clock):
    """With the pass-through fake age the bundle is zstd(tar): check the manifest inside."""
    cfg = make_config(world.tmp)
    r = go(world, cfg, clock)
    bundle = next(Path(cfg.local.path).iterdir())
    raw = subprocess.run(["zstd", "-dc", str(bundle)], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        assert [m.name for m in tar.getmembers()] == ["manifest.json", "sources/data/a.txt"]
        manifest = json.loads(tar.extractfile("manifest.json").read())
    assert manifest["content_hash"] == r.content_hash and manifest["run_id"] == r.run_id
    assert manifest["tiers"] == ["daily", "weekly"] and manifest["format"] == 1
    assert manifest["sources"][0]["files"][0]["path"] == "sources/data/a.txt"


def _dir_config(world):
    d = world.tmp / "appbackups"
    d.mkdir(exist_ok=True)
    cfg = make_config(world.tmp)
    cfg.sources[0] = DirSource(name="app", type="dir", path=str(d), select="new_since_last")
    return cfg, d


def test_dir_marker_advances_only_after_a_successful_run(world, clock, monkeypatch):
    from backup_ledger.agent.sources.dir import DirPrimitive

    monkeypatch.setattr(run_mod, "get_primitive", lambda type_name: DirPrimitive())
    cfg, d = _dir_config(world)
    (d / "one.tar").write_text("first")
    old = time.time() - 3600
    os.utime(d / "one.tar", (old, old))
    marker = world.state / "source-state" / "app.json"

    world.admin.delete_bucket(Bucket="backups-test-weekly")  # the upload fails
    r1 = go(world, cfg, clock)
    assert r1.status == "failed"
    assert not marker.exists()

    world.admin.create_bucket(Bucket="backups-test-weekly")
    clock.t += timedelta(hours=1)
    r2 = go(world, cfg, clock)  # the same file ships again
    assert r2.status == "uploaded" and r2.sources[0]["files"] == 1
    assert json.loads(marker.read_text())["last_mtime_ns"] > 0

    clock.t += timedelta(hours=1)
    r3 = go(world, cfg, clock)  # nothing new since the committed marker
    assert r3.status == "failed" and "no new file" in r3.error
