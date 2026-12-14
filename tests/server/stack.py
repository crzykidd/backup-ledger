"""A server wired to moto buckets and a local alert stub, for the worker and page tests."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import boto3
from sqlalchemy import select

from backup_ledger.server import tokens
from backup_ledger.server.app import create_app
from backup_ledger.server.config import (
    BucketConfig,
    NtfyAlert,
    ServerConfig,
    WebhookAlert,
)
from backup_ledger.server.logic.listing import list_versions
from backup_ledger.server.models import Job
from backup_ledger.server.worker import Worker
from tests.server.conftest import make_settings

DAILY = "backups-example-daily"
WEEKLY = "backups-example-weekly"
SECRETS = {
    "BL_LIST_DAILY_KEY_ID": "AKIADAILYKEYIDSECRET1234",
    "BL_LIST_DAILY_KEY": "daily-list-key-SECRETVALUE-aaaa",
    "BL_LIST_WEEKLY_KEY_ID": "AKIAWEEKLYKEYIDSECRET5678",
    "BL_LIST_WEEKLY_KEY": "weekly-list-key-SECRETVALUE-bbbb",
    "BL_HEALTH_TOKEN": "health-token-SECRETVALUE-cccc",
    "BL_WEBHOOK_SECRET": "webhook-hmac-SECRETVALUE-dddd",
    "BL_NTFY_TOKEN": "ntfy-bearer-SECRETVALUE-eeee",
}
NTFY_TOPIC = "private-topic-SECRETVALUE-ffff"


class Capture(BaseHTTPRequestHandler):
    log: list[tuple[str, dict[str, str], bytes]] = []
    code = 200

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Capture.log.append((self.path, dict(self.headers), body))
        self.send_response(Capture.code)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


def start_stub() -> tuple[HTTPServer, str]:
    Capture.log = []
    Capture.code = 200
    srv = HTTPServer(("127.0.0.1", 0), Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def moto_lister(endpoint, region, key_id, key, bucket, prefix):
    """The real lister, pointed at moto (custom endpoints are not intercepted)."""
    return list_versions("", "us-east-1", key_id, key, bucket, prefix)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Stack:
    def __init__(
        self,
        tmp_path,
        stub_url: str,
        lister=moto_lister,
        with_ntfy: bool = False,
        health_token=False,
    ):
        alerts: list[Any] = [
            WebhookAlert(type="webhook", url=stub_url + "/hook", secret_env="BL_WEBHOOK_SECRET")
        ]
        if with_ntfy:
            alerts.append(
                NtfyAlert(type="ntfy", url=f"{stub_url}/{NTFY_TOPIC}", token_env="BL_NTFY_TOKEN")
            )
        env = {k: v for k, v in SECRETS.items() if health_token or k != "BL_HEALTH_TOKEN"}
        config = ServerConfig(
            buckets=[
                BucketConfig(
                    name=DAILY,
                    endpoint="https://s3.example.com",
                    key_id_env="BL_LIST_DAILY_KEY_ID",
                    key_env="BL_LIST_DAILY_KEY",
                ),
                BucketConfig(
                    name=WEEKLY,
                    endpoint="https://s3.example.com",
                    key_id_env="BL_LIST_WEEKLY_KEY_ID",
                    key_env="BL_LIST_WEEKLY_KEY",
                ),
            ],
            alerts=alerts,
        )
        self.settings = make_settings(tmp_path, config=config, environ=env)
        self.app = create_app(self.settings)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.now_offset = timedelta(0)
        self.worker = Worker(
            self.settings,
            self.app.extensions["bl_sessionmaker"],
            lister=lister,
            clock=lambda: datetime.now(UTC) + self.now_offset,
            debounce=0,
        )
        self.s3 = boto3.client("s3", region_name="us-east-1")
        for bucket in (DAILY, WEEKLY):
            self.s3.create_bucket(Bucket=bucket)
            self.s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            )
        self.tokens: dict[str, str] = {}
        self.seq = 0

    def db(self):
        return self.app.extensions["bl_sessionmaker"]()

    def token(self, slug: str = "forgejo") -> str:
        if slug not in self.tokens:
            with self.db() as s:
                job = tokens.create_job(s, slug, actor="test")
                self.tokens[slug] = tokens.mint(s, job, actor="test")
                s.commit()
        return self.tokens[slug]

    def job_id(self, slug: str = "forgejo") -> int:
        with self.db() as s:
            return s.scalar(select(Job.id).where(Job.slug == slug))

    def put(self, key: str, size: int = 100, bucket: str = DAILY) -> None:
        self.s3.put_object(Bucket=bucket, Key=key, Body=b"x" * size)

    def hide(self, key: str, bucket: str = DAILY) -> None:
        self.s3.delete_object(Bucket=bucket, Key=key)  # no version id: adds a delete marker

    def key(self, slug: str = "forgejo", tier: str = "daily") -> str:
        self.seq += 1
        return f"{slug}/{tier}/2026/12/20261214T03{self.seq:04d}Z-run{self.seq:04d}.tar.zst.age"

    def post(self, payload: dict[str, Any], slug: str = "forgejo"):
        return self.client.post(
            "/api/v1/reports",
            data=json.dumps(payload),
            headers={"Authorization": f"Bearer {self.token(slug)}"},
            content_type="application/json",
        )

    def uploaded(self, key: str, size: int = 100, run_id: str | None = None, **kw: Any) -> dict:
        """Report an ``uploaded`` run for ``key`` (put the object separately)."""
        now = datetime.now(UTC)
        run_id = run_id or f"run-{key[-12 : -12 + 12]}-{self.seq}"
        payload = {
            "api_revision": 1,
            "job": "forgejo",
            "run_id": run_id,
            "status": "uploaded",
            "host": "app-host-1",
            "agent_version": "0.1.0",
            "recipe": "forgejo-postgres",
            "started_at": iso(now - timedelta(minutes=2)),
            "ended_at": iso(now),
            "schedule": "0 * * * *",
            "timezone": "UTC",
            "next_run_at": iso(now + timedelta(hours=1)),
            "tiers": ["daily"],
            "upload": {"skip_unchanged": True, "max_upload_age": "24h"},
            "content_hash": "sha256:" + "ab" * 32,
            "sources": [{"name": "db", "type": "postgres", "status": "ok", "bytes": 5, "files": 1}],
            "bundle": {
                "bytes": size,
                "uploads": [{"tier": "daily", "bucket": DAILY, "object_key": key, "bytes": size}],
            },
        }
        payload.update(kw)
        return payload

    def unchanged(self, since_run_id: str, key: str, size: int = 100, **kw: Any) -> dict:
        base = self.uploaded(key, size, **kw)
        self.seq += 1
        base.update(
            run_id=f"unch-{self.seq}",
            status="unchanged",
            bundle=None,
            sources=[],
            unchanged_since={
                "run_id": since_run_id,
                "uploaded_at": base["ended_at"],
                "bytes": size,
                "uploads": [{"tier": "daily", "bucket": DAILY, "object_key": key, "bytes": size}],
            },
        )
        base.update(kw)
        return base

    def webhooks(self) -> list[dict[str, Any]]:
        return [json.loads(body) for path, _h, body in Capture.log if path == "/hook"]
