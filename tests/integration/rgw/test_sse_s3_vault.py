"""Pytest wrapper for RGW SSE-S3 with Vault tests."""

import uuid

import pytest

from test_rgw_sse_s3_vault import SSES3VaultTest, VaultClient

pytestmark = [pytest.mark.vault, pytest.mark.ocp, pytest.mark.destructive, pytest.mark.slow]


@pytest.fixture(scope="module")
def sse_vault_context(rgw_config, rgw_credentials, vault_stack):
    """Initialize SSE-S3 test harness with optional Vault stack."""
    vault_client = None
    if rgw_config.vault_addr and rgw_config.vault_token:
        vault_client = VaultClient(rgw_config.vault_addr, rgw_config.vault_token)
        if not vault_client.health_check():
            pytest.skip("Vault health check failed")

    tester = SSES3VaultTest(
        rgw_config.endpoint,
        rgw_credentials["access_key"],
        rgw_credentials["secret_key"],
        rgw_config.region,
        vault_client=vault_client,
    )
    yield tester
    if rgw_config.cleanup:
        tester.cleanup()


@pytest.fixture
def sse_bucket(sse_vault_context, rgw_config):
    """Per-test bucket for SSE scenarios."""
    bucket_name = f"{rgw_config.bucket_prefix}-sse-{uuid.uuid4().hex[:8]}"
    sse_vault_context.create_bucket(bucket_name)
    yield bucket_name


def test_per_object_encryption(sse_vault_context, sse_bucket):
    result = sse_vault_context.test_per_object_encryption(sse_bucket)
    assert result.get("tests", {}).get("upload_with_sse", {}).get("success", False)


def test_per_bucket_encryption(sse_vault_context, sse_bucket):
    result = sse_vault_context.test_per_bucket_encryption(sse_bucket)
    tests = result.get("tests", {})
    assert any(test.get("success") for test in tests.values())


def test_vault_integration(sse_vault_context, sse_bucket, rgw_config, vault_stack):
    if vault_stack is None and not rgw_config.vault_addr:
        pytest.skip("Vault stack not configured; use --setup-vault-on-ocp")
    result = sse_vault_context.test_vault_integration(sse_bucket, rgw_config.vault_key_name)
    tests = result.get("tests", {})
    assert tests.get("vault_encrypt_decrypt", {}).get("success", False)
