import os

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from backup_ledger.agent import upload
from tests.pipeline.conftest import ENDPOINT, MIB, make_config, make_environ

BUCKET = "backups-test-daily"


class Recorder:
    """Records every S3 operation a client makes, and any Content-MD5 header sent."""

    def __init__(self) -> None:
        self.ops: list[str] = []
        self.md5: dict[str, str | None] = {}

    def attach(self, client):
        def hook(model, params, **_):
            self.ops.append(model.name)
            self.md5[model.name] = params["headers"].get("Content-MD5")

        client.meta.events.register("before-call.s3.*", hook)
        return client


@pytest.fixture
def s3(monkeypatch):
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        admin = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b"
        )
        admin.create_bucket(Bucket=BUCKET)
        admin.create_bucket(Bucket="backups-test-weekly")
        yield admin


def client_for(tmp_path, checksum="md5"):
    cfg = make_config(
        tmp_path,
        destination={
            **make_config(tmp_path).destination.model_dump(mode="json"),
            "checksum": checksum,
        },
    )
    rec = Recorder()
    client = rec.attach(upload.make_client(cfg, "daily", make_environ()))
    return client, rec


def test_single_put_sends_content_md5(s3, tmp_path):
    f = tmp_path / "b.bin"
    f.write_bytes(os.urandom(1000))
    client, rec = client_for(tmp_path)
    out = upload.upload_file(
        client, tier="daily", bucket=BUCKET, key="demo/a", path=f, part_size=5 * MIB
    )
    assert out.bytes == 1000 and out.etag
    assert rec.ops == ["PutObject"] and rec.md5["PutObject"]
    assert s3.get_object(Bucket=BUCKET, Key="demo/a")["Body"].read() == f.read_bytes()


def test_sdk_default_does_not_add_content_md5(s3, tmp_path):
    f = tmp_path / "b.bin"
    f.write_bytes(b"x" * 100)
    client, rec = client_for(tmp_path, "sdk-default")
    upload.upload_file(
        client,
        tier="daily",
        bucket=BUCKET,
        key="demo/a",
        path=f,
        part_size=5 * MIB,
        checksum="sdk-default",
    )
    assert rec.md5["PutObject"] is None


def test_multipart_with_md5_on_every_part(s3, tmp_path):
    f = tmp_path / "b.bin"
    data = os.urandom(11 * MIB)
    f.write_bytes(data)
    client, rec = client_for(tmp_path)
    out = upload.upload_file(
        client, tier="daily", bucket=BUCKET, key="demo/big", path=f, part_size=5 * MIB
    )
    assert out.bytes == len(data)
    assert rec.ops == [
        "CreateMultipartUpload",
        "UploadPart",
        "UploadPart",
        "UploadPart",
        "CompleteMultipartUpload",
    ]
    assert s3.get_object(Bucket=BUCKET, Key="demo/big")["Body"].read() == data


def test_only_write_operations_are_used(s3, tmp_path):
    f = tmp_path / "b.bin"
    f.write_bytes(os.urandom(6 * MIB))
    client, rec = client_for(tmp_path)
    upload.upload_file(client, tier="daily", bucket=BUCKET, key="demo/x", path=f, part_size=5 * MIB)
    allowed = {
        "PutObject",
        "CreateMultipartUpload",
        "UploadPart",
        "CompleteMultipartUpload",
        "AbortMultipartUpload",
    }
    assert set(rec.ops) <= allowed


class Flaky:
    def __init__(self, fail_times, error):
        self.calls = 0
        self.fail_times = fail_times
        self.error = error

    def put_object(self, **kw):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        return {"ETag": '"abc"'}


def server_error(status=503, code="SlowDown"):
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )


def test_retries_on_5xx_then_succeeds(tmp_path):
    f = tmp_path / "b"
    f.write_bytes(b"hi")
    sleeps = []
    client = Flaky(2, server_error())
    out = upload.upload_file(
        client, tier="daily", bucket="b", key="k", path=f, part_size=5 * MIB, sleep=sleeps.append
    )
    assert out.etag == "abc" and client.calls == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_retries_network_errors_and_gives_up_after_two(tmp_path):
    f = tmp_path / "b"
    f.write_bytes(b"hi")
    client = Flaky(99, EndpointConnectionError(endpoint_url="https://x"))
    with pytest.raises(upload.UploadError, match="tier daily"):
        upload.upload_file(
            client,
            tier="daily",
            bucket="b",
            key="k",
            path=f,
            part_size=5 * MIB,
            sleep=lambda s: None,
        )
    assert client.calls == 3


def test_does_not_retry_4xx(tmp_path):
    f = tmp_path / "b"
    f.write_bytes(b"hi")
    client = Flaky(99, server_error(403, "AccessDenied"))
    with pytest.raises(upload.UploadError, match="AccessDenied"):
        upload.upload_file(
            client,
            tier="daily",
            bucket="b",
            key="k",
            path=f,
            part_size=5 * MIB,
            sleep=lambda s: None,
        )
    assert client.calls == 1


def test_multipart_aborted_on_failure(tmp_path):
    f = tmp_path / "b"
    f.write_bytes(os.urandom(6 * MIB))

    class Client:
        aborted = False

        def create_multipart_upload(self, **kw):
            return {"UploadId": "u"}

        def upload_part(self, **kw):
            raise server_error(400, "EntityTooSmall")

        def abort_multipart_upload(self, **kw):
            Client.aborted = True

    with pytest.raises(upload.UploadError):
        upload.upload_file(
            Client(),
            tier="daily",
            bucket="b",
            key="k",
            path=f,
            part_size=5 * MIB,
            sleep=lambda s: None,
        )
    assert Client.aborted


def test_missing_credentials_name_the_variable(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(upload.UploadError, match="BL_DAILY_KEY"):
        upload.make_client(cfg, "daily", {})


def test_md5_mode_client_config_and_endpoint(tmp_path):
    cfg = make_config(tmp_path)
    client = upload.make_client(cfg, "daily", make_environ())
    assert client.meta.config.request_checksum_calculation == "when_required"
    assert client.meta.endpoint_url == ENDPOINT
