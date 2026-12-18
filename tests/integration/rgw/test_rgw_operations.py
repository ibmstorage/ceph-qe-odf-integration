"""Pytest wrapper for basic RGW operations workflow."""

import uuid

import pytest

from legacy.rgw_operations import (
    create_bucket_boto3,
    create_s3_client,
    get_object_boto3,
    list_buckets_boto3,
    list_objects_boto3,
    put_object_boto3,
)

pytestmark = pytest.mark.workflow


@pytest.fixture(scope="module")
def ops_s3_client(rgw_config, rgw_credentials):
    """S3 client for workflow operations."""
    client = create_s3_client(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        rgw_config.verify_ssl,
    )
    assert client is not None
    return client


def test_create_and_list_bucket(ops_s3_client, rgw_config):
    bucket_name = f"{rgw_config.bucket_prefix}-ops-{uuid.uuid4().hex[:8]}"
    assert create_bucket_boto3(ops_s3_client, bucket_name)
    buckets = list_buckets_boto3(ops_s3_client)
    assert bucket_name in buckets
    if rgw_config.cleanup:
        ops_s3_client.delete_bucket(Bucket=bucket_name)


def test_put_get_list_object(ops_s3_client, test_bucket):
    key = "workflow-object.txt"
    data = b"pytest workflow object data"
    assert put_object_boto3(ops_s3_client, test_bucket, key, data)
    retrieved = get_object_boto3(ops_s3_client, test_bucket, key)
    assert retrieved == data
    objects = list_objects_boto3(ops_s3_client, test_bucket)
    assert key in objects
