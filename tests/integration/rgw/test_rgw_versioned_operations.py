"""Pytest wrapper for RGW versioned operations workflow."""

import uuid
from argparse import Namespace

import pytest

from legacy.rgw_versioned_operations import run_versioning_workflow

pytestmark = [pytest.mark.workflow, pytest.mark.ocp, pytest.mark.slow]


def _build_versioned_workflow_args(rgw_config, ocp_session):
    return Namespace(
        ocp_mode=rgw_config.ocp_mode,
        namespace=rgw_config.namespace if ocp_session else None,
        pod_name=ocp_session.pod_name if ocp_session else None,
        endpoint_url=rgw_config.endpoint,
        access_key=rgw_config.access_key,
        secret_key=rgw_config.secret_key,
        rgw_user=None,
        rgw_realm=rgw_config.rgw_realm,
        rgw_zonegroup=rgw_config.rgw_zonegroup,
        rgw_zone=rgw_config.rgw_zone,
        region=rgw_config.region,
        create_user=True,
        bucket_name=f"{rgw_config.bucket_prefix}-ver-{uuid.uuid4().hex[:8]}",
        version_count=3,
        no_verify_ssl=not rgw_config.verify_ssl,
        cleanup=rgw_config.cleanup,
    )


def test_versioned_operations_workflow(rgw_config, ocp_session):
    if not rgw_config.ocp_mode or ocp_session is None:
        pytest.skip("Versioned operations workflow requires --ocp-mode")
    args = _build_versioned_workflow_args(rgw_config, ocp_session)
    assert run_versioning_workflow(args) is True
