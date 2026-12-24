"""End-to-end: the real agent image against Postgres and MinIO (design §4, §7.0).

Marked ``integration``; skipped when Docker is unavailable. It builds the agent image,
runs three backups, restores the newest bundle by hand with the §7.0 commands and checks
that no report carries a secret. Throwaway keys and containers only; everything is removed
afterwards.

Env overrides: ``BL_E2E_IMAGE`` (use a prebuilt agent image instead of building),
``BL_E2E_MINIO_IMAGE`` (default ``bitnamilegacy/minio:latest``: it bundles ``mc``).
"""
# ruff: noqa: S603, S607, S101

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import boto3
import pytest
import yaml
from botocore.config import Config

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
MINIO_IMAGE = os.environ.get("BL_E2E_MINIO_IMAGE", "bitnamilegacy/minio:latest")
PG_IMAGE = "postgres:17"
TIERS = ("frequent", "daily", "weekly")
DB = "appdb"


def docker(*args: str, check: bool = True, input: str | None = None, timeout: int = 300):
    proc = subprocess.run(
        ["docker", *args], capture_output=True, text=True, input=input, timeout=timeout
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:3])} failed: {proc.stderr[-800:]}")
    return proc


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return docker("info", check=False, timeout=30).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


class ReportStub:
    """Records every POST to /api/v1/reports."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                stub.bodies.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def reports(self) -> list[dict[str, Any]]:
        return [json.loads(b) for b in self.bodies]

    def final(self) -> list[dict[str, Any]]:
        return [r for r in self.reports() if r["status"] != "running"]


class Stack:
    """Everything the tests share. Built once per module."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.uid = uuid.uuid4().hex[:8]
        self.net = f"bl-e2e-{self.uid}"
        self.pg = f"bl-e2e-pg-{self.uid}"
        self.minio = f"bl-e2e-minio-{self.uid}"
        self.containers = [self.pg, self.minio]
        self.volumes: list[str] = []
        self.pg_password = "pg-" + secrets.token_hex(12)
        self.root_user = "e2eroot"
        self.root_secret = "root-" + secrets.token_hex(16)
        self.writer_id = "e2ewriter"
        self.writer_secret = "writer-" + secrets.token_hex(16)
        self.report_token = "tok-" + secrets.token_hex(12)
        self.image = ""
        self.stub = ReportStub()
        self.data = tmp / "data"
        self.config_dir = tmp / "config"
        self.work = tmp / "work"
        self.state_vol = f"bl-e2e-state-{self.uid}"
        self.volumes.append(self.state_vol)
        self.s3: Any = None
        self.public_key = ""
        self.identity = self.work / "identity.txt"

    # -- setup

    def start(self) -> None:
        for d in (self.data, self.config_dir, self.work):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o755)
        self.image = os.environ.get("BL_E2E_IMAGE") or self._build_image()
        docker("network", "create", self.net)
        (self.data / "note.txt").write_text("hello from the e2e data dir\n")
        (self.data / "note.txt").chmod(0o644)
        self._start_postgres()
        self._start_minio()
        self._make_identity()
        self.write_config()

    def _build_image(self) -> str:
        tag = f"backup-ledger-agent:e2e-{self.uid}"
        docker("build", "-f", "docker/agent.Dockerfile", "-t", tag, str(ROOT), timeout=900)
        self.built_tag = tag
        return tag

    def _start_postgres(self) -> None:
        docker(
            "run", "-d", "--name", self.pg, "--network", self.net,
            "-e", f"POSTGRES_PASSWORD={self.pg_password}", "-e", f"POSTGRES_DB={DB}",
            PG_IMAGE,
        )  # fmt: skip
        self.wait(lambda: self.psql("select 1").returncode == 0, "postgres", 90)
        self.psql("create table items (id serial primary key, name text)")
        self.psql("insert into items (name) values ('seed-row')")

    def psql(self, sql: str, container: str | None = None, db: str = DB):
        return docker(
            "exec", container or self.pg, "psql", "-U", "postgres", "-d", db, "-Atc", sql,
            check=False,
        )  # fmt: skip

    def _start_minio(self) -> None:
        docker(
            "run", "-d", "--name", self.minio, "--network", self.net, "-p", "127.0.0.1::9000",
            "-e", f"MINIO_ROOT_USER={self.root_user}",
            "-e", f"MINIO_ROOT_PASSWORD={self.root_secret}",
            MINIO_IMAGE,
        )  # fmt: skip
        port = docker("port", self.minio, "9000/tcp").stdout.split(":")[-1].strip()
        self.s3 = boto3.client(
            "s3",
            endpoint_url=f"http://127.0.0.1:{port}",
            region_name="us-east-1",
            aws_access_key_id=self.root_user,
            aws_secret_access_key=self.root_secret,
            config=Config(retries={"max_attempts": 5}, s3={"addressing_style": "path"}),
        )
        self.wait(lambda: self._ok(self.s3.list_buckets), "minio", 90)
        for tier in TIERS:
            bucket = f"backups-e2e-{tier}"
            self.s3.create_bucket(Bucket=bucket)
            self.s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
                    "Resource": ["arn:aws:s3:::backups-e2e-*/e2e/*"],
                }
            ],
        }
        docker(
            "exec", "-i", self.minio, "sh", "-c", "cat > /tmp/putonly.json",
            input=json.dumps(policy),
        )  # fmt: skip
        script = (
            "export MC_CONFIG_DIR=/tmp/mc; "
            f"mc alias set local http://127.0.0.1:9000 {self.root_user} {self.root_secret} && "
            "mc admin policy create local putonly /tmp/putonly.json && "
            f"mc admin user add local {self.writer_id} {self.writer_secret} && "
            f"mc admin policy attach local putonly --user {self.writer_id}"
        )
        docker("exec", self.minio, "sh", "-c", script)

    @staticmethod
    def _ok(fn: Any) -> bool:
        try:
            fn()
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def wait(cond: Any, what: str, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if cond():
                return
            time.sleep(1)
        raise AssertionError(f"{what} did not become ready in {seconds}s")

    def _make_identity(self) -> None:
        out = docker("run", "--rm", "--entrypoint", "age-keygen", self.image).stdout
        self.identity.write_text(out)
        self.identity.chmod(0o600)
        self.public_key = re.search(r"public key: (age1\w+)", out).group(1)

    def write_config(self, schedule: str | None = None, report: bool = True) -> Path:
        cfg: dict[str, Any] = {
            "job": "e2e",
            "sources": [
                {
                    "name": "db",
                    "type": "postgres",
                    "host": self.pg,
                    "database": DB,
                    "user": "postgres",
                    "password_env": "PG_PASSWORD",
                    "pg_major": 17,
                },
                {"name": "data", "type": "files", "path": "/source/data"},
            ],  # fmt: skip
            "encryption": {"recipients": [self.public_key]},
            "destination": {
                "endpoint": f"http://{self.minio}:9000",
                "region": "us-east-1",
                "checksum": "md5",
                "tiers": {
                    t: {
                        "bucket": f"backups-e2e-{t}",
                        "key_id_env": f"BL_{t.upper()}_KEY_ID",
                        "key_env": f"BL_{t.upper()}_KEY",
                    }
                    for t in TIERS
                },
            },
            "local": {"path": "/state/bundles", "keep": 1},
        }
        if schedule:
            cfg["schedule"] = schedule
        if report:
            cfg["report"] = {
                "url": f"http://host.docker.internal:{self.stub.port}",
                "token_env": "BL_REPORT_TOKEN",
            }
        path = self.config_dir / "agent.yml"
        path.write_text(yaml.safe_dump(cfg))
        path.chmod(0o644)
        return path

    # -- running the agent

    def env_file(self, key_id: str, key: str) -> Path:
        lines = [f"PG_PASSWORD={self.pg_password}", f"BL_REPORT_TOKEN={self.report_token}"]
        for t in TIERS:
            lines += [f"BL_{t.upper()}_KEY_ID={key_id}", f"BL_{t.upper()}_KEY={key}"]
        path = self.work / "agent.env"
        path.write_text("\n".join(lines) + "\n")
        path.chmod(0o600)
        return path

    def agent_args(self, key_id: str, key: str, state_vol: str | None = None) -> list[str]:
        return [
            "--network", self.net, "--add-host", "host.docker.internal:host-gateway",
            "--env-file", str(self.env_file(key_id, key)),
            "-e", "BL_CONFIG=/config/agent.yml",
            "-v", f"{self.config_dir}:/config:ro", "-v", f"{self.data}:/source/data:ro",
            "-v", f"{state_vol or self.state_vol}:/state",
        ]  # fmt: skip

    def agent(self, *cmd: str, key_id: str | None = None, key: str | None = None):
        args = self.agent_args(key_id or self.writer_id, key or self.writer_secret)
        return docker("run", "--rm", *args, self.image, *cmd, check=False, timeout=300)

    def objects(self, tier: str) -> list[str]:
        resp = self.s3.list_object_versions(Bucket=f"backups-e2e-{tier}")
        return sorted(v["Key"] for v in resp.get("Versions", []))

    def counts(self) -> dict[str, int]:
        return {t: len(self.objects(t)) for t in TIERS}

    def newest(self, tier: str) -> str:
        return self.objects(tier)[-1]

    # -- teardown

    def stop(self) -> None:
        for c in self.containers:
            docker("rm", "-f", "-v", c, check=False)
        for v in self.volumes:
            docker("volume", "rm", "-f", v, check=False)
        docker("network", "rm", self.net, check=False)
        if getattr(self, "built_tag", None):
            docker("rmi", "-f", self.built_tag, check=False)
        self.stub.httpd.shutdown()
        # Files written by containers as another uid in bind mounts (none expected).


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory):
    if not _docker_available():
        pytest.skip("Docker is not available")
    s = Stack(tmp_path_factory.mktemp("e2e"))
    try:
        s.start()
        yield s
    finally:
        s.stop()


@pytest.fixture(scope="module")
def history() -> dict[str, Any]:
    """Results of the ordered steps, shared by the tests below (they run in file order)."""
    return {}


# -- the tests, in order ----------------------------------------------------------


def test_keycheck_warns_for_the_root_key(stack: Stack):
    proc = stack.agent("keycheck", key_id=stack.root_user, key=stack.root_secret)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "write key can ListObjects" in proc.stdout
    assert "all write keys are write-only" not in proc.stdout
    assert stack.root_secret not in proc.stdout + proc.stderr


def test_keycheck_is_clean_for_a_put_only_key(stack: Stack):
    proc = stack.agent("keycheck")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "all write keys are write-only (3 tiers, 12 calls denied)" in proc.stdout


def test_run1_uploads_to_every_tier(stack: Stack, history):
    proc = stack.agent("run", "--once")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("uploaded: tiers=frequent,daily,weekly"), proc.stdout
    assert stack.counts() == {"frequent": 1, "daily": 1, "weekly": 1}
    for tier in TIERS:
        assert stack.newest(tier).startswith(f"e2e/{tier}/")


def test_run2_unchanged_uploads_nothing(stack: Stack):
    proc = stack.agent("run", "--once")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("unchanged"), proc.stdout
    assert stack.counts() == {"frequent": 1, "daily": 1, "weekly": 1}


def test_run3_after_a_change_uploads_to_frequent_only(stack: Stack):
    assert stack.psql("insert into items (name) values ('row-added-after-run-1')").returncode == 0
    proc = stack.agent("run", "--once")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("uploaded: tiers=frequent "), proc.stdout
    assert stack.counts() == {"frequent": 2, "daily": 1, "weekly": 1}


def test_manual_restore_procedure_of_design_7_0(stack: Stack):
    """Download with the root key, then the §7.0 commands, verbatim apart from paths."""
    key = stack.newest("frequent")
    bundle = stack.work / "bundle.tar.zst.age"
    stack.s3.download_file("backups-e2e-frequent", key, str(bundle))
    out = stack.work / "restore-out"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(mode=0o777)
    out.chmod(0o777)
    script = (
        "set -eu; "
        "age -d -i identity.txt bundle.tar.zst.age | zstd -d | tar -x -C restore-out; "
        "cd restore-out; "
        "jq -r '.sources[].files[] | \"\\(.sha256)  \\(.path)\"' manifest.json"
        " | sha256sum -c --strict -"
    )
    proc = docker(
        "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "sh",
        "-v", f"{stack.work}:/work", "-w", "/work", stack.image, "-c", script,
        check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAILED" not in proc.stdout and "OK" in proc.stdout
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["job"] == "e2e"
    assert (out / "sources" / "data" / "note.txt").read_text().startswith("hello")

    # Restore the SQL into a fresh postgres and look for the row inserted before run 3.
    dump = out / "sources" / "db" / f"{DB}.sql"
    fresh = f"bl-e2e-pgrestore-{stack.uid}"
    stack.containers.append(fresh)
    docker(
        "run", "-d", "--name", fresh, "-e", "POSTGRES_PASSWORD=restore-only",
        "-v", f"{dump}:/restore/{DB}.sql:ro", PG_IMAGE,
    )  # fmt: skip
    stack.wait(lambda: stack.psql("select 1", fresh, "postgres").returncode == 0, "restore pg", 90)
    docker("exec", fresh, "createdb", "-U", "postgres", DB)
    restore = docker(
        "exec", fresh, "psql", "-U", "postgres", "-d", DB, "-v", "ON_ERROR_STOP=1",
        "-f", f"/restore/{DB}.sql", check=False,
    )  # fmt: skip
    assert restore.returncode == 0, restore.stderr
    rows = stack.psql("select name from items order by id", fresh).stdout.split()
    assert rows == ["seed-row", "row-added-after-run-1"]


def test_reports_arrived_without_secrets(stack: Stack):
    final = stack.stub.final()
    assert [r["status"] for r in final] == ["uploaded", "unchanged", "uploaded"]
    assert {r["job"] for r in final} == {"e2e"}
    blob = b"\n".join(stack.stub.bodies).decode()
    for secret in (
        stack.root_secret, stack.writer_secret, stack.pg_password, stack.report_token,
    ):  # fmt: skip
        assert secret not in blob


def test_serve_starts_answers_healthz_and_stops_cleanly(stack: Stack):
    stack.write_config(schedule="* * * * *", report=False)
    vol = f"bl-e2e-state-serve-{stack.uid}"
    stack.volumes.append(vol)
    name = f"bl-e2e-serve-{stack.uid}"
    stack.containers.append(name)
    args = stack.agent_args(stack.writer_id, stack.writer_secret, vol)
    docker("run", "-d", "--name", name, *args, stack.image, "serve")

    def answered() -> bool:
        probe = docker(
            "run", "--rm", "--network", stack.net, "--entrypoint", "curl", stack.image,
            "-s", "-o", "/dev/null", "-w", "%{http_code}", f"http://{name}:8080/healthz",
            check=False,
        )  # fmt: skip
        return probe.stdout.strip() in {"200", "503"}

    stack.wait(answered, "serve /healthz", 60)
    started = time.time()
    docker("stop", "-t", "35", name, timeout=60)
    elapsed = time.time() - started
    state = json.loads(docker("inspect", name, "--format", "{{json .State}}").stdout)
    assert elapsed < 35, f"shutdown took {elapsed:.0f}s"
    assert state["ExitCode"] == 0, state
    logs = docker("logs", name).stderr
    assert "health endpoint on port 8080" in logs
    assert "stopped" in logs
    assert "write key can" not in logs  # the put-only key passed the startup key check
    for secret in (stack.writer_secret, stack.pg_password):
        assert secret not in logs
