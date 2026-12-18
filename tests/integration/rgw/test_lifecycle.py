"""Pytest wrapper for RGW lifecycle policy tests."""

import uuid

import pytest

from legacy.test_rgw_lifecycle import LifecycleTester
from legacy.test_rgw_lifecycle import test_abort_incomplete_multipart as run_abort_incomplete_multipart
from legacy.test_rgw_lifecycle import test_delete_lifecycle_config as run_delete_lifecycle_config
from legacy.test_rgw_lifecycle import test_delete_marker_expiration as run_delete_marker_expiration
from legacy.test_rgw_lifecycle import test_lifecycle_rule_disable as run_lifecycle_rule_disable
from legacy.test_rgw_lifecycle import test_multiple_lifecycle_rules as run_multiple_lifecycle_rules
from legacy.test_rgw_lifecycle import test_noncurrent_version_expiration as run_noncurrent_version_expiration
from legacy.test_rgw_lifecycle import test_object_expiration as run_object_expiration
from legacy.test_rgw_lifecycle import test_prefix_based_expiration as run_prefix_based_expiration
from legacy.test_rgw_lifecycle import test_size_based_expiration as run_size_based_expiration
from legacy.test_rgw_lifecycle import test_tag_based_expiration as run_tag_based_expiration


@pytest.fixture(scope="module")
def lifecycle_tester(rgw_config, rgw_credentials):
    """Lifecycle tester for the primary user."""
    return LifecycleTester(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        rgw_config.verify_ssl,
    )


@pytest.fixture(scope="module")
def lifecycle_bucket(lifecycle_tester, rgw_config):
    """Shared bucket for lifecycle module tests."""
    bucket_name = f"{rgw_config.bucket_prefix}-lifecycle-{uuid.uuid4().hex[:8]}"
    assert lifecycle_tester.create_bucket(bucket_name)
    yield bucket_name
    if rgw_config.cleanup:
        lifecycle_tester.delete_lifecycle_configuration(bucket_name)
        try:
            response = lifecycle_tester.s3_client.list_objects_v2(Bucket=bucket_name)
            for obj in response.get("Contents", []):
                lifecycle_tester.s3_client.delete_object(Bucket=bucket_name, Key=obj["Key"])
            lifecycle_tester.s3_client.delete_bucket(Bucket=bucket_name)
        except Exception:
            pass


def _run_and_clear(tester, bucket, test_fn):
    result = test_fn(tester, bucket)
    tester.delete_lifecycle_configuration(bucket)
    assert result


@pytest.mark.slow
def test_object_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_object_expiration)


@pytest.mark.slow
def test_noncurrent_version_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_noncurrent_version_expiration)


@pytest.mark.slow
def test_delete_marker_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_delete_marker_expiration)


def test_abort_incomplete_multipart(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_abort_incomplete_multipart)


@pytest.mark.slow
def test_size_based_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_size_based_expiration)


@pytest.mark.slow
def test_tag_based_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_tag_based_expiration)


@pytest.mark.slow
def test_prefix_based_expiration(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_prefix_based_expiration)


def test_multiple_lifecycle_rules(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_multiple_lifecycle_rules)


def test_lifecycle_rule_disable(lifecycle_tester, lifecycle_bucket):
    _run_and_clear(lifecycle_tester, lifecycle_bucket, run_lifecycle_rule_disable)


def test_delete_lifecycle_config(lifecycle_tester, lifecycle_bucket):
    assert run_delete_lifecycle_config(lifecycle_tester, lifecycle_bucket)
