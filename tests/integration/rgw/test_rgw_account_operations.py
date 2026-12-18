"""Pytest wrapper for RGW account operations workflow."""

import tempfile
import uuid
from argparse import Namespace

import pytest

from legacy.rgw_account_operations import run_workflow

pytestmark = [pytest.mark.workflow, pytest.mark.ocp]


def _build_account_workflow_args(rgw_config, ocp_session):
    return Namespace(
        namespace=rgw_config.namespace if ocp_session else None,
        endpoint_url=rgw_config.endpoint,
        account_name=f"pytest-acct-{uuid.uuid4().hex[:8]}",
        account_id=None,
        root_user=None,
        rgw_realm=rgw_config.rgw_realm,
        rgw_zonegroup=rgw_config.rgw_zonegroup,
        rgw_zone=rgw_config.rgw_zone,
        num_users=2,
        user_prefix="acctuser",
        num_buckets=1,
        bucket_prefix=f"{rgw_config.bucket_prefix}-acct-",
        num_objects=2,
        object_prefix="obj-",
        download_dir=tempfile.mkdtemp(prefix="rgw_acct_dl_"),
        profile="default",
        region=rgw_config.region,
        save_credentials=None,
    )


def test_account_operations_workflow(rgw_config, ocp_session):
    if not rgw_config.ocp_mode or ocp_session is None:
        pytest.skip("Account operations workflow requires --ocp-mode")
    args = _build_account_workflow_args(rgw_config, ocp_session)
    assert run_workflow(args) == 0
