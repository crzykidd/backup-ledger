import logging

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

from backup_ledger.agent import keycheck, upload
from tests.pipeline.conftest import make_config, make_environ


def denied(op, code="AccessDenied", status=403):
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, op
    )


class Client:
    def __init__(self, exc=None, per_op=None):
        self.exc, self.per_op, self.calls = exc, per_op or {}, []

    def _go(self, op):
        self.calls.append(op)
        exc = self.per_op.get(op, self.exc)
        if exc:
            raise exc
        return {}

    def list_objects_v2(self, **kw):
        return self._go("list_objects_v2")

    def get_object(self, **kw):
        return self._go("get_object")

    def head_object(self, **kw):
        return self._go("head_object")

    def head_bucket(self, **kw):
        return self._go("head_bucket")

    # Anything that writes must never be called.
    def __getattr__(self, name):
        raise AssertionError(f"keycheck called {name}")


def test_moto_allows_everything_so_every_call_warns(tmp_path):
    cfg = make_config(tmp_path)
    with mock_aws():
        admin = boto3.client("s3", region_name="us-east-1")
        for t in ("daily", "weekly"):
            admin.create_bucket(Bucket=f"backups-test-{t}")
        warnings = keycheck.check_keys(cfg, make_environ())
    assert len(warnings) == 8  # 4 calls x 2 tiers
    assert (
        "tier daily: write key can ListObjects; it should be write-only (see docs/providers.md)"
        in warnings
    )
    for op in ("GetObject", "HeadObject", "HeadBucket"):
        assert any(op in w and "tier weekly" in w for w in warnings)


def test_all_denied_gives_no_warnings_and_logs_confirmation(tmp_path, monkeypatch, caplog):
    cfg = make_config(tmp_path)
    clients = {}

    def fake(config, tier, environ):
        clients[tier] = Client(denied("x"))
        return clients[tier]

    monkeypatch.setattr(upload, "make_client", fake)
    with caplog.at_level(logging.INFO, logger="backup_ledger.keycheck"):
        assert keycheck.check_keys(cfg, make_environ()) == []
    assert all(len(c.calls) == 4 for c in clients.values())
    assert any(
        "denied ListObjects, GetObject, HeadObject, HeadBucket" in r.message for r in caplog.records
    )


def test_404_on_get_or_head_counts_as_allowed(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    missing = denied("x", "NoSuchKey", 404)
    monkeypatch.setattr(
        upload,
        "make_client",
        lambda c, t, e: Client(
            denied("x"), {"get_object": missing, "head_object": denied("x", "404", 404)}
        ),
    )
    warnings = keycheck.check_keys(cfg, make_environ())
    assert len(warnings) == 4  # GetObject and HeadObject, for two tiers
    assert all("404" in w for w in warnings)


def test_unknown_errors_are_not_silently_ok(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    monkeypatch.setattr(
        upload, "make_client", lambda c, t, e: Client(denied("x", "NoSuchBucket", 404))
    )
    warnings = keycheck.check_keys(cfg, make_environ())
    assert len(warnings) == 8 and all("could not check" in w for w in warnings)


def test_missing_key_env_is_a_warning(tmp_path):
    warnings = keycheck.check_keys(make_config(tmp_path), {})
    assert len(warnings) == 2 and "BL_DAILY_KEY" in warnings[0]
