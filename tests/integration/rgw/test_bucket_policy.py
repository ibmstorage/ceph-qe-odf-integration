"""Pytest wrapper for RGW bucket policy tests."""

import uuid

import pytest

from legacy.test_rgw_bucket_policy import BucketPolicyTester
from legacy.test_rgw_bucket_policy import test_allow_all_users_get as run_allow_all_users_get
from legacy.test_rgw_bucket_policy import test_cross_user_access as run_cross_user_access
from legacy.test_rgw_bucket_policy import test_delete_bucket_policy as run_delete_bucket_policy
from legacy.test_rgw_bucket_policy import test_deny_delete_policy as run_deny_delete_policy
from legacy.test_rgw_bucket_policy import test_list_bucket_policy as run_list_bucket_policy
from legacy.test_rgw_bucket_policy import test_multiple_statements as run_multiple_statements
from legacy.test_rgw_bucket_policy import test_prefix_based_access as run_prefix_based_access
from legacy.test_rgw_bucket_policy import test_public_read_policy as run_public_read_policy
from legacy.test_rgw_bucket_policy import test_public_write_policy as run_public_write_policy


@pytest.fixture(scope="module")
def policy_tester(rgw_config, rgw_credentials):
    """Bucket policy tester for the primary user."""
    return BucketPolicyTester(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        rgw_config.verify_ssl,
    )


@pytest.fixture(scope="module")
def policy_bucket(policy_tester, rgw_config):
    """Shared bucket for bucket policy module tests."""
    bucket_name = f"{rgw_config.bucket_prefix}-bucket-policy-{uuid.uuid4().hex[:8]}"
    assert policy_tester.create_bucket(bucket_name)
    yield bucket_name
    if rgw_config.cleanup:
        policy_tester.cleanup_bucket(bucket_name)


def test_public_read_policy(policy_tester, policy_bucket, rgw_config):
    assert run_public_read_policy(
        policy_tester, policy_bucket, rgw_config.endpoint, rgw_config.verify_ssl
    )
    policy_tester.delete_bucket_policy(policy_bucket)


def test_public_write_policy(policy_tester, policy_bucket, rgw_config):
    assert run_public_write_policy(
        policy_tester, policy_bucket, rgw_config.endpoint, rgw_config.verify_ssl
    )
    policy_tester.delete_bucket_policy(policy_bucket)


def test_cross_user_access(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_cross_user_access(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_allow_all_users_get(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_allow_all_users_get(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_deny_delete_policy(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_deny_delete_policy(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_prefix_based_access(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_prefix_based_access(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_list_bucket_policy(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_list_bucket_policy(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_multiple_statements(policy_tester, policy_bucket, secondary_rgw_credentials):
    assert run_multiple_statements(policy_tester, policy_bucket, secondary_rgw_credentials)
    policy_tester.delete_bucket_policy(policy_bucket)


def test_delete_bucket_policy(policy_tester, policy_bucket):
    assert run_delete_bucket_policy(policy_tester, policy_bucket)
