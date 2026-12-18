"""RGW quota smoke coverage; uses temporary owners and local/admin toolbox access."""
import pytest
from legacy.test_rgw_quota import CASES, QuotaTester


@pytest.mark.parametrize("scope,limit", CASES)
def test_quota_enforcement(rgw_config, ocp_session, scope, limit):
    tester = QuotaTester(
        rgw_config.endpoint, namespace=rgw_config.namespace,
        pod=ocp_session.pod_name if ocp_session else None,
        realm=rgw_config.rgw_realm, zonegroup=rgw_config.rgw_zonegroup,
        zone=rgw_config.rgw_zone, region=rgw_config.region,
        verify_ssl=rgw_config.verify_ssl, cleanup=rgw_config.cleanup,
    )
    tester.run_case(scope, limit)
