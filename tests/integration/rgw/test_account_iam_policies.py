"""Pytest wrapper for RGW Account IAM policy tests."""

import time

import pytest

from legacy.test_rgw_account_iam_policies import OCPRGWAccountManager, RGWAccountIAMTest

pytestmark = [pytest.mark.ocp]


@pytest.fixture(scope="module")
def iam_test_context(rgw_config, ocp_session):
    """Create RGW account, root user, and IAM test harness."""
    assert ocp_session is not None, "IAM account tests require --ocp-mode"
    account_mgr = OCPRGWAccountManager(
        namespace=rgw_config.namespace,
        rgw_realm=rgw_config.rgw_realm,
        rgw_zonegroup=rgw_config.rgw_zonegroup,
        rgw_zone=rgw_config.rgw_zone,
    )
    if not account_mgr.check_oc_available():
        pytest.fail("oc command not available")
    if not account_mgr.find_toolbox_pod():
        pytest.fail("Ceph toolbox pod not found")

    endpoint_url = rgw_config.endpoint

    account_name = f"pytest-account-{int(time.time())}"
    account_info = account_mgr.create_account(
        account_name=account_name,
        email=f"{account_name}@example.com",
    )
    root_user_id = f"{account_name}_root"
    root_user = account_mgr.create_user(
        user_id=root_user_id,
        account_id=account_info["id"],
        display_name=root_user_id,
        email=f"root-{account_name}@example.com",
        account_root=True,
    )

    tester = RGWAccountIAMTest(
        endpoint_url=endpoint_url,
        root_access_key=root_user["access_key"],
        root_secret_key=root_user["secret_key"],
        region=rgw_config.region,
        account_manager=account_mgr,
        verify_ssl=rgw_config.verify_ssl,
    )

    iam_users = []
    for index in range(1, 3):
        user_name = f"iam-user-{index}"
        tester.create_iam_user(user_name)
        tester.create_access_key(user_name)
        iam_users.append(user_name)

    policy_arns = tester.get_managed_policy_arns()
    for user_name in iam_users:
        tester.attach_user_policy(user_name, policy_arns["AmazonS3FullAccess"])
        tester.attach_user_policy(user_name, policy_arns["AmazonSNSFullAccess"])

    yield tester, iam_users

    if rgw_config.cleanup:
        tester.cleanup()


def test_iam_user_s3_operations(iam_test_context):
    tester, iam_users = iam_test_context
    credentials = tester.iam_user_credentials[iam_users[0]]
    result = tester.test_s3_operations(credentials, iam_users[0])
    assert result["create_bucket"]
    assert result["put_object"]
    assert result["get_object"]


def test_iam_user_sns_operations(iam_test_context):
    tester, iam_users = iam_test_context
    credentials = tester.iam_user_credentials[iam_users[1]]
    result = tester.test_sns_operations(credentials, iam_users[1])
    assert result["create_topic"]
    assert result["list_topics"]
    assert result["subscribe_notification"]
    assert result["emit_object_event"]
