"""Pytest wrapper for RGW STS AssumeRole tests."""

import time

import pytest

from test_rgw_sts_assume_role import STSRoleTest

pytestmark = [pytest.mark.sts, pytest.mark.ocp]


@pytest.fixture(scope="module")
def sts_tester(rgw_config, ocp_session, request):
    """STS role test harness with IAM-capable admin and assume-role principal."""
    assert ocp_session is not None, "STS tests require --ocp-mode"

    use_ocp = rgw_config.ocp_mode or request.config.getoption("--create-user")
    tester = STSRoleTest(
        rgw_config.endpoint,
        None,
        None,
        rgw_config.region,
        use_ocp=use_ocp,
        ocp_namespace=rgw_config.namespace,
        rgw_realm=rgw_config.rgw_realm,
        rgw_zonegroup=rgw_config.rgw_zonegroup,
        rgw_zone=rgw_config.rgw_zone,
    )
    tester.setup_test_bucket()
    yield tester
    if rgw_config.cleanup:
        tester.cleanup()


def _assert_s3_ops(result):
    assert result["put_object"]
    assert result["get_object"]
    assert result["list_objects"]


@pytest.mark.parametrize(
    "policy_key",
    ["full_access", "read_only", "write_only", "deny_delete", "bucket_specific"],
)
def test_assume_role_policies(sts_tester, policy_key):
    policies = sts_tester.get_permission_policies()
    safe_key = policy_key.replace("_", "-")
    role_name = f"sts-pytest-{safe_key}-{int(time.time())}"
    trust_policy = sts_tester.create_trust_policy()
    role_arn = sts_tester.create_role_with_policy(
        role_name, trust_policy, policies[policy_key]
    )
    credentials = sts_tester.test_assume_role(role_arn, f"{role_name}-session")
    if policy_key == "read_only":
        seed_key = f"readonly-seed-{int(time.time())}.txt"
        seed_data = "read-only seed object"
        sts_tester.s3_client.put_object(
            Bucket=sts_tester.test_bucket,
            Key=seed_key,
            Body=seed_data.encode("utf-8"),
        )
        result = sts_tester.test_s3_operations_with_credentials(
            credentials,
            policy_key,
            existing_object_key=seed_key,
            existing_object_data=seed_data,
        )
        assert result["get_object"] and result["list_objects"]
        assert not result["put_object"]
    else:
        result = sts_tester.test_s3_operations_with_credentials(credentials, policy_key)
        if policy_key == "write_only":
            assert result["put_object"]
        elif policy_key == "deny_delete":
            assert result["put_object"] and not result["delete_object"]
        else:
            _assert_s3_ops(result)


@pytest.mark.keycloak
def test_assume_role_with_web_identity(sts_tester, keycloak_available, request):
    if request.config.getoption("--skip-sts-web-identity") or not keycloak_available:
        pytest.skip("WebIdentity tests skipped or Keycloak unavailable")

    from keycloak import Keycloak

    policies = sts_tester.get_permission_policies()
    role_name = f"sts-webid-{int(time.time())}"
    trust_policy = sts_tester.create_trust_policy(federated=True)
    role_arn = sts_tester.create_role_with_policy(
        role_name, trust_policy, policies["full_access"]
    )

    keycloak = Keycloak()
    web_identity_token = getattr(keycloak, "token", None) or getattr(
        keycloak, "get_token", lambda: None
    )()
    if not web_identity_token:
        pytest.skip("Could not obtain WebIdentity token from Keycloak helper")

    credentials = sts_tester.test_assume_role_with_web_identity(
        role_arn, web_identity_token, f"{role_name}-session"
    )
    result = sts_tester.test_s3_operations_with_credentials(
        credentials, "web_identity_full_access"
    )
    _assert_s3_ops(result)
