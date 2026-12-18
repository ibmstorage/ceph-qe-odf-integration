"""Pytest wrapper for RGW CORS tests."""

import uuid
from datetime import datetime

import pytest

from legacy.test_rgw_cors import CORSTest, REQUESTS_AVAILABLE

pytestmark = pytest.mark.skipif(not REQUESTS_AVAILABLE, reason="requests library required")


def _header(headers, name):
    """Case-insensitive HTTP header lookup."""
    if not headers:
        return None
    if name in headers:
        return headers[name]
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def _has_cors_allow_origin(headers):
    return _header(headers, "Access-Control-Allow-Origin") is not None


@pytest.fixture(scope="module")
def cors_tester(rgw_config, rgw_credentials):
    """CORS test client."""
    return CORSTest(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        rgw_config.verify_ssl,
    )


@pytest.fixture(scope="module")
def cors_bucket(cors_tester, rgw_config):
    """Bucket with a test object for CORS scenarios."""
    bucket_name = f"{rgw_config.bucket_prefix}-cors-{uuid.uuid4().hex[:8]}"
    key = "test-cors-object.txt"
    assert cors_tester.create_bucket(bucket_name)
    data = f"CORS test object created at {datetime.now().isoformat()}"
    assert cors_tester.put_object(bucket_name, key, data)
    yield bucket_name, key
    if rgw_config.cleanup:
        cors_tester.delete_bucket(bucket_name, force=True)


def test_set_and_get_basic_cors(cors_tester, cors_bucket):
    bucket_name, _ = cors_bucket
    rules = [
        {
            "AllowedOrigins": ["http://example.com"],
            "AllowedMethods": ["GET", "PUT", "POST", "DELETE"],
            "AllowedHeaders": ["*"],
            "ExposeHeaders": ["ETag", "x-amz-request-id"],
            "MaxAgeSeconds": 3000,
        }
    ]
    assert cors_tester.put_cors_configuration(bucket_name, rules)
    retrieved = cors_tester.get_cors_configuration(bucket_name)
    assert retrieved is not None and len(retrieved) > 0


def test_cors_preflight_allowed_origin(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    result = cors_tester.test_cors_preflight(
        bucket_name, key, "http://example.com", "GET", ["Content-Type"]
    )
    assert result and result["success"]
    assert _has_cors_allow_origin(result["headers"])


def test_cors_preflight_disallowed_origin(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    result = cors_tester.test_cors_preflight(
        bucket_name, key, "http://notallowed.com", "GET"
    )
    assert result is not None


def test_cors_get_request(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    result = cors_tester.test_cors_request(bucket_name, key, "http://example.com", "GET")
    assert result and result["success"]
    assert _has_cors_allow_origin(result["headers"])


def test_cors_wildcard_origin(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    rules = [
        {
            "AllowedOrigins": ["*"],
            "AllowedMethods": ["GET", "HEAD"],
            "AllowedHeaders": ["*"],
            "MaxAgeSeconds": 3000,
        }
    ]
    assert cors_tester.put_cors_configuration(bucket_name, rules)
    result = cors_tester.test_cors_request(bucket_name, key, "http://anywhere.com", "GET")
    assert result and result["success"]
    assert _has_cors_allow_origin(result["headers"])


def test_cors_multiple_rules(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    rules = [
        {
            "AllowedOrigins": ["http://example.com"],
            "AllowedMethods": ["GET", "PUT"],
            "AllowedHeaders": ["*"],
            "MaxAgeSeconds": 3000,
        },
        {
            "AllowedOrigins": ["http://another.com"],
            "AllowedMethods": ["GET", "DELETE"],
            "AllowedHeaders": ["Content-Type"],
            "ExposeHeaders": ["ETag"],
            "MaxAgeSeconds": 1800,
        },
    ]
    assert cors_tester.put_cors_configuration(bucket_name, rules)
    retrieved = cors_tester.get_cors_configuration(bucket_name)
    assert retrieved is not None and len(retrieved) == 2
    assert cors_tester.test_cors_request(bucket_name, key, "http://example.com", "GET")["success"]
    assert cors_tester.test_cors_request(bucket_name, key, "http://another.com", "GET")["success"]


def test_delete_cors_configuration(cors_tester, cors_bucket):
    bucket_name, key = cors_bucket
    assert cors_tester.delete_cors_configuration(bucket_name)
    retrieved = cors_tester.get_cors_configuration(bucket_name)
    assert retrieved is None
    result = cors_tester.test_cors_request(bucket_name, key, "http://example.com", "GET")
    if result:
        assert not _has_cors_allow_origin(result["headers"])
