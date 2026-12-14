import boto3
import pytest
from moto import mock_aws

from backup_ledger.server.logic.listing import ListingError, list_versions

BUCKET = "backups-example-daily"


def put_fixture(s3):
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    s3.put_object(Bucket=BUCKET, Key="job/daily/a", Body=b"1234")
    s3.put_object(Bucket=BUCKET, Key="job/daily/a", Body=b"12345678")
    s3.put_object(Bucket=BUCKET, Key="job/daily/b", Body=b"x")
    s3.delete_object(Bucket=BUCKET, Key="job/daily/b")  # hide marker
    s3.put_object(Bucket=BUCKET, Key="other/daily/c", Body=b"x")


@mock_aws
def test_lists_versions_and_markers_under_prefix_only():
    s3 = boto3.client("s3", region_name="us-east-1")
    put_fixture(s3)
    versions, markers = list_versions(
        "", "us-east-1", "AKIATEST", "secretsecret", BUCKET, "job/daily/"
    )
    assert sorted((v.key, v.size, v.is_latest) for v in versions) == [
        ("job/daily/a", 4, False),
        ("job/daily/a", 8, True),
        ("job/daily/b", 1, False),
    ]
    assert [(m.key, m.is_latest) for m in markers] == [("job/daily/b", True)]
    assert all(v.version_id and v.last_modified.tzinfo for v in versions)


@mock_aws
def test_paginates(monkeypatch):
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    for i in range(25):
        s3.put_object(Bucket=BUCKET, Key=f"job/daily/{i:02d}", Body=b"x")
    from botocore.paginate import PageIterator

    pages = []
    orig = PageIterator._make_request

    def spy(self, current_kwargs):
        pages.append(1)
        return orig(self, {**current_kwargs, "MaxKeys": 10})

    monkeypatch.setattr(PageIterator, "_make_request", spy)
    versions, _ = list_versions("", "us-east-1", "AKIATEST", "secretsecret", BUCKET, "job/daily/")
    assert len(versions) == 25 and len(pages) >= 3


@mock_aws
def test_only_list_object_versions_is_called():
    s3 = boto3.client("s3", region_name="us-east-1")
    put_fixture(s3)
    seen = []

    class Spy:
        """Wraps a client built exactly like the lister builds its own."""

    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secretsecret",
    )
    client.meta.events.register("before-call.s3.*", lambda model, **kw: seen.append(model.name))
    list_versions("", "us-east-1", "AKIATEST", "secretsecret", BUCKET, "job/", client=client)
    assert seen and set(seen) == {"ListObjectVersions"}


@mock_aws
def test_default_client_only_calls_list_object_versions(monkeypatch):
    import botocore.client

    s3 = boto3.client("s3", region_name="us-east-1")
    put_fixture(s3)
    seen = []
    orig = botocore.client.BaseClient._make_api_call

    def spy(self, operation_name, api_params):
        seen.append(operation_name)
        return orig(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", spy)
    list_versions("", "us-east-1", "AKIATEST", "secretsecret", BUCKET, "job/")
    assert set(seen) == {"ListObjectVersions"}


@mock_aws
def test_error_is_redacted():
    with pytest.raises(ListingError) as exc:
        list_versions(
            "", "us-east-1", "AKIAVERYSECRETID1234", "topsecretkeyvalue", "no-such-bucket", "j/"
        )
    msg = str(exc.value)
    assert "no-such-bucket" in msg
    assert "...1234" in msg
    assert "topsecretkeyvalue" not in msg
    assert "AKIAVERYSECRETID1234" not in msg
    assert "NoSuchBucket" in msg


def test_unreachable_endpoint_error_is_redacted():
    with pytest.raises(ListingError) as exc:
        list_versions(
            "http://127.0.0.1:9",
            "us-east-1",
            "AKIAVERYSECRETID1234",
            "topsecretkeyvalue",
            "b",
            "j/",
        )
    assert "topsecretkeyvalue" not in str(exc.value)
    assert "AKIAVERYSECRETID1234" not in str(exc.value)
