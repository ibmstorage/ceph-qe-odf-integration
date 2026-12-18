"""Pytest wrapper for RGW SSE-S3 with Vault tests."""

import uuid

import pytest

from legacy.test_rgw_sse_s3_vault import SSES3VaultTest, VaultClient

pytestmark = [pytest.mark.vault, pytest.mark.ocp, pytest.mark.destructive, pytest.mark.slow]


@pytest.fixture(scope="module")
def sse_vault_context(rgw_config, rgw_credentials, vault_stack):
    """Initialize SSE-S3 test harness with optional Vault stack."""
    vault_client = None
    tester = None
    try:
        if rgw_config.vault_addr and rgw_config.vault_token:
            ca_bundle = vault_stack.export_route_ca() if vault_stack else None
            vault_client = VaultClient(rgw_config.vault_addr, rgw_config.vault_token, ca_bundle=ca_bundle)
            if not vault_client.health_check():
                pytest.fail("Required Vault health check failed; verify the Vault CA bundle")
        tester = SSES3VaultTest(
            rgw_config.endpoint,
            rgw_credentials["access_key"],
            rgw_credentials["secret_key"],
            rgw_config.region,
            vault_client=vault_client,
        )
        yield tester
    finally:
        try:
            if tester and rgw_config.cleanup:
                tester.cleanup()
        finally:
            if vault_client:
                vault_client.session.close()
            if vault_stack:
                vault_stack.cleanup_route_ca()


@pytest.fixture
def sse_bucket(sse_vault_context, rgw_config):
    """Per-test bucket for SSE scenarios."""
    bucket_name = f"{rgw_config.bucket_prefix}-sse-{uuid.uuid4().hex[:8]}"
    assert sse_vault_context.create_bucket(bucket_name)
    yield bucket_name


def test_per_object_encryption(sse_vault_context, sse_bucket):
    result = sse_vault_context.test_per_object_encryption(sse_bucket)
    checks = result.get("tests", {})
    assert checks and all(check.get("success") for check in checks.values())


def test_per_bucket_encryption(sse_vault_context, sse_bucket):
    result = sse_vault_context.test_per_bucket_encryption(sse_bucket)
    tests = result.get("tests", {})
    assert tests and all(test.get("success") for test in tests.values())


def test_vault_integration(sse_vault_context, sse_bucket, rgw_config, vault_stack):
    if vault_stack is None and not rgw_config.vault_addr:
        pytest.skip("Vault stack not configured; use --setup-vault-on-ocp")
    result = sse_vault_context.test_vault_integration(sse_bucket, rgw_config.vault_key_name)
    tests = result.get("tests", {})
    assert tests and all(check.get("success") for check in tests.values())
