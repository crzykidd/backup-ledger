"""End-to-end: the real server image against MinIO with versioned buckets (design §6).

Marked ``integration``; skipped when Docker is unavailable. It builds the server image,
starts it next to MinIO with a list-only key, completes first-run setup over HTTP with the
setup-token file, mints a job token through the admin pages, posts a report for an object
put into MinIO, waits for ``/health/jobs/<job>`` to turn ``200 ok``, then hides the object
(a delete without a version ID) and waits for the ``503 tamper`` response. Throwaway keys
and containers only; everything is removed afterwards.

Env overrides: ``BL_E2E_SERVER_IMAGE`` (use a prebuilt image instead of building),
``BL_E2E_MINIO_IMAGE`` (default ``bitnamilegacy/minio:latest``).
"""
# ruff: noqa: S603, S607, S101, S310

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.config import Config

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
MINIO_IMAGE = os.environ.get("BL_E2E_MINIO_IMAGE", "bitnamilegacy/minio:latest")
JOB = "e2e-job"
BUCKET = "backups-e2e-daily"


def docker(*args: str, check: bool = True, timeout: int = 300, input: str | None = None):
    proc = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, input=input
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


def wait(cond: Any, what: str, seconds: float) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if cond():
                return
        except Exception:  # noqa: BLE001, S110
            pass
        time.sleep(1)
    raise AssertionError(f"{what} did not happen within {seconds}s")


class Http:
    """A tiny cookie-keeping HTTP client (the server's insecure-cookie dev mode)."""

    def __init__(self, base: str) -> None:
        self.base = base
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect()
        )

    def request(self, method: str, path: str, data: dict[str, str] | None = None, **headers: str):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method)
        req.add_header("Origin", self.base)
        for name, value in headers.items():
            req.add_header(name.replace("_", "-"), value)
        try:
            resp = self.opener.open(req, timeout=15)
        except urllib.error.HTTPError as exc:
            resp = exc
        return resp.status if hasattr(resp, "status") else resp.code, resp.read().decode()

    def get(self, path: str, **headers: str):
        return self.request("GET", path, **headers)

    def post_form(self, path: str, data: dict[str, str], page: str | None = None):
        _, html = self.get(page or path)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        return self.request("POST", path, {"csrf_token": token, **data})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any):  # noqa: ARG002
        return None


class Stack:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.uid = uuid.uuid4().hex[:8]
        self.net = f"bl-e2e-srv-{self.uid}"
        self.minio = f"bl-e2e-srv-minio-{self.uid}"
        self.server = f"bl-e2e-srv-app-{self.uid}"
        self.data_vol = f"bl-e2e-srv-data-{self.uid}"
        self.root_user, self.root_secret = "e2eroot", "root-" + secrets.token_hex(16)
        self.list_id, self.list_secret = "e2elister", "list-" + secrets.token_hex(16)
        self.admin_pw = "e2e-pass-" + secrets.token_hex(12)
        self.health_token = "health-" + secrets.token_hex(8)
        self.image = ""
        self.s3: Any = None
        self.http: Http | None = None

    def start(self) -> None:
        self.image = os.environ.get("BL_E2E_SERVER_IMAGE") or self._build_image()
        docker("network", "create", self.net)
        docker("volume", "create", self.data_vol)
        self._start_minio()
        self._start_server()

    def _build_image(self) -> str:
        tag = f"backup-ledger-server:e2e-{self.uid}"
        docker("build", "-f", "docker/server.Dockerfile", "-t", tag, str(ROOT), timeout=900)
        self.built_tag = tag
        return tag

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
        wait(lambda: self.s3.list_buckets() is not None, "minio", 90)
        self.s3.create_bucket(Bucket=BUCKET)
        self.s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:ListBucketVersions"],
                    "Resource": ["arn:aws:s3:::backups-e2e-*"],
                }
            ],
        }
        docker(
            "exec", "-i", self.minio, "sh", "-c", "cat > /tmp/listonly.json",
            input=json.dumps(policy),
        )  # fmt: skip
        script = (
            "export MC_CONFIG_DIR=/tmp/mc; "
            f"mc alias set local http://127.0.0.1:9000 {self.root_user} {self.root_secret} && "
            "mc admin policy create local listonly /tmp/listonly.json && "
            f"mc admin user add local {self.list_id} {self.list_secret} && "
            f"mc admin policy attach local listonly --user {self.list_id}"
        )
        docker("exec", self.minio, "sh", "-c", script)

    def _start_server(self) -> None:
        config = self.tmp / "server.yml"
        config.write_text(
            "buckets:\n"
            f"  - name: {BUCKET}\n"
            f"    endpoint: http://{self.minio}:9000\n"
            "    region: us-east-1\n"
            "    key_id_env: BL_LIST_KEY_ID\n"
            "    key_env: BL_LIST_KEY\n"
            "defaults:\n"
            "  verify_interval: 10s\n"
        )
        config.chmod(0o644)
        docker(
            "run", "-d", "--name", self.server, "--network", self.net, "-p", "127.0.0.1::8080",
            "-v", f"{self.data_vol}:/data",
            "-v", f"{config}:/config/server.yml:ro",
            "-e", "BL_INSECURE_COOKIES=1",
            "-e", f"BL_LIST_KEY_ID={self.list_id}",
            "-e", f"BL_LIST_KEY={self.list_secret}",
            "-e", f"BL_HEALTH_TOKEN={self.health_token}",
            self.image,
        )  # fmt: skip
        port = docker("port", self.server, "8080/tcp").stdout.split(":")[-1].strip()
        self.http = Http(f"http://127.0.0.1:{port}")
        wait(lambda: self.http.get("/healthz")[0] == 200, "server /healthz", 60)

    def health(self, path: str) -> tuple[int, str]:
        code, body = self.http.get(f"{path}?token={self.health_token}")
        return code, body.strip()

    def stop(self) -> None:
        for c in (self.server, self.minio):
            docker("rm", "-f", "-v", c, check=False)
        docker("volume", "rm", "-f", self.data_vol, check=False)
        docker("network", "rm", self.net, check=False)
        if getattr(self, "built_tag", None):
            docker("rmi", "-f", self.built_tag, check=False)


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory):
    if not _docker_available():
        pytest.skip("Docker is not available")
    s = Stack(tmp_path_factory.mktemp("e2e-server"))
    try:
        s.start()
        yield s
    finally:
        s.stop()


def test_setup_report_verify_then_tamper(stack: Stack):
    http = stack.http
    # First-run setup with the one-time token from /data.
    setup_token = docker("exec", stack.server, "cat", "/data/setup-token").stdout.strip()
    assert http.get("/")[0] == 302  # not logged in: setup first
    status, html = http.post_form(
        "/setup",
        {
            "setup_token": setup_token,
            "username": "admin",
            "password": stack.admin_pw,
            "confirm": stack.admin_pw,
        },
    )
    assert status == 302, re.findall(r"<li>(.*?)</li>", html)
    assert http.get("/setup")[0] == 404  # closed after the first admin

    # Mint a job token through the admin flow.
    status, html = http.post_form("/jobs/new", {"slug": JOB})
    assert status == 201
    token = re.search(r"BL_REPORT_TOKEN=(blr_[A-Za-z0-9_-]+)", html).group(1)
    assert stack.health(f"/health/jobs/{JOB}") == (200, "awaiting first report")

    # An object in the versioned bucket, and a report that matches it.
    key = f"{JOB}/daily/2026/12/20261214T030012Z-e2e00001.tar.zst.age"
    stack.s3.put_object(Bucket=BUCKET, Key=key, Body=b"x" * 2048)
    now = datetime.now(UTC)
    stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    report = {
        "api_revision": 1,
        "job": JOB,
        "run_id": "e2e-run-1",
        "status": "uploaded",
        "host": "e2e-host",
        "agent_version": "0.1.0",
        "started_at": stamp(now - timedelta(minutes=1)),
        "ended_at": stamp(now),
        "schedule": "0 * * * *",
        "timezone": "UTC",
        "next_run_at": stamp(now + timedelta(hours=1)),
        "tiers": ["daily"],
        "upload": {"skip_unchanged": True, "max_upload_age": "24h"},
        "content_hash": "sha256:" + "ab" * 32,
        "sources": [{"name": "files", "type": "files", "status": "ok", "bytes": 10, "files": 1}],
        "bundle": {
            "bytes": 2048,
            "uploads": [{"tier": "daily", "bucket": BUCKET, "object_key": key, "bytes": 2048}],
        },
    }
    req = urllib.request.Request(
        stack.http.base + "/api/v1/reports",
        data=json.dumps(report).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        assert resp.status == 201

    # Verified through the list-only key: the debounce is 30 s, the sweep 10 s.
    wait(lambda: stack.health(f"/health/jobs/{JOB}") == (200, "ok"), "200 ok after verify", 150)
    assert stack.health("/health") == (200, "ok")
    assert stack.http.get(f"/health/jobs/{JOB}")[0] == 401  # the token is required

    # Hide the object without a version ID (what a write-only key can do on some providers).
    stack.s3.delete_object(Bucket=BUCKET, Key=key)
    wait(
        lambda: (r := stack.health(f"/health/jobs/{JOB}"))[0] == 503 and "tamper" in r[1],
        "503 tamper after hiding the object",
        90,
    )
    code, body = stack.health("/health")
    assert code == 503 and body.startswith(f"{JOB}: tamper")

    # The status pages render, and no secret is in them.
    for path in ("/", f"/jobs/{JOB}", "/buckets", "/alerts"):
        status, html = http.get(path)
        assert status == 200, path
        for secret in (stack.list_secret, stack.root_secret, stack.health_token, token):
            assert secret not in html, (path, secret[:8])
    assert "tamper" in http.get(f"/jobs/{JOB}")[1]
