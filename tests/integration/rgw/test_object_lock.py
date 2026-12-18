"""Pytest wrapper for RGW Object Lock tests."""

import uuid
from datetime import datetime, timedelta

import pytest

from legacy.test_rgw_object_lock import ObjectLockTester

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def object_lock_tester(rgw_config, rgw_credentials):
    """Object Lock tester."""
    return ObjectLockTester(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        rgw_config.verify_ssl,
    )


@pytest.fixture(scope="module")
def object_lock_bucket(object_lock_tester, rgw_config):
    """Bucket with Object Lock enabled."""
    bucket_name = f"{rgw_config.bucket_prefix}-objlock-{uuid.uuid4().hex[:8]}"
    assert object_lock_tester.create_bucket_with_object_lock(bucket_name)
    yield bucket_name
    if rgw_config.cleanup:
        object_lock_tester.delete_bucket(bucket_name, force=True)


def test_get_object_lock_configuration(object_lock_tester, object_lock_bucket):
    config = object_lock_tester.get_object_lock_configuration(object_lock_bucket)
    assert config is not None


def test_compliance_retention_blocks_delete(object_lock_tester, object_lock_bucket):
    key = "compliance-test-object.txt"
    retain_until = datetime.utcnow() + timedelta(days=7)
    version_id = object_lock_tester.put_object_with_retention(
        object_lock_bucket, key, "COMPLIANCE data", "COMPLIANCE", retain_until
    )
    assert version_id is not None
    deleted, _ = object_lock_tester.test_delete_protected_object(
        object_lock_bucket, key, version_id
    )
    assert not deleted


def test_governance_retention_blocks_delete(object_lock_tester, object_lock_bucket):
    key = "governance-test-object.txt"
    retain_until = datetime.utcnow() + timedelta(days=7)
    version_id = object_lock_tester.put_object_with_retention(
        object_lock_bucket, key, "GOVERNANCE data", "GOVERNANCE", retain_until
    )
    assert version_id is not None
    deleted, _ = object_lock_tester.test_delete_protected_object(
        object_lock_bucket, key, version_id, bypass_governance=False
    )
    assert not deleted


def test_legal_hold_blocks_delete(object_lock_tester, object_lock_bucket):
    key = "legalhold-test-object.txt"
    version_id = object_lock_tester.put_object_with_legal_hold(
        object_lock_bucket, key, "legal hold data", legal_hold=True
    )
    assert version_id is not None
    deleted, _ = object_lock_tester.test_delete_protected_object(
        object_lock_bucket, key, version_id
    )
    assert not deleted


def test_get_retention_and_legal_hold(object_lock_tester, object_lock_bucket):
    suffix = uuid.uuid4().hex[:8]
    compliance_key = f"get-retention-compliance-{suffix}.txt"
    legalhold_key = f"get-retention-legalhold-{suffix}.txt"
    retain_until = datetime.utcnow() + timedelta(days=7)

    compliance_version_id = object_lock_tester.put_object_with_retention(
        object_lock_bucket,
        compliance_key,
        "COMPLIANCE data for get-retention test",
        "COMPLIANCE",
        retain_until,
    )
    assert compliance_version_id is not None

    legalhold_version_id = object_lock_tester.put_object_with_legal_hold(
        object_lock_bucket,
        legalhold_key,
        "legal hold data for get-retention test",
        legal_hold=True,
    )
    assert legalhold_version_id is not None

    retention = object_lock_tester.get_object_retention(
        object_lock_bucket, compliance_key, compliance_version_id
    )
    assert retention is not None
    assert retention.get("Mode") == "COMPLIANCE"

    status = object_lock_tester.get_object_legal_hold(
        object_lock_bucket, legalhold_key, legalhold_version_id
    )
    assert status == "ON"


def test_remove_legal_hold_allows_delete(object_lock_tester, object_lock_bucket):
    key = "legalhold-test-object.txt"
    response = object_lock_tester.s3_client.list_object_versions(
        Bucket=object_lock_bucket, Prefix=key
    )
    version_id = response["Versions"][0]["VersionId"]
    assert object_lock_tester.put_object_legal_hold(
        object_lock_bucket, key, "OFF", version_id
    )
    deleted, _ = object_lock_tester.test_delete_protected_object(
        object_lock_bucket, key, version_id
    )
    assert deleted


def test_default_bucket_retention(object_lock_tester, object_lock_bucket):
    default_rule = {
        "DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}
    }
    assert object_lock_tester.put_object_lock_configuration(object_lock_bucket, default_rule)
    default_key = "default-retention-object.txt"
    response = object_lock_tester.s3_client.put_object(
        Bucket=object_lock_bucket,
        Key=default_key,
        Body=b"Object with default retention",
    )
    version_id = response.get("VersionId")
    retention = object_lock_tester.get_object_retention(
        object_lock_bucket, default_key, version_id
    )
    assert retention is not None
    assert retention.get("Mode") == "GOVERNANCE"
