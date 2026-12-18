"""Shared pytest fixtures for RGW integration tests."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
LEGACY_DIR = REPO_ROOT / "legacy"
# Expose the legacy package and its standalone dependencies. Pytest can prepend
# tests/ again during collection, so wrappers must import scripts as legacy.*.
for directory in (str(REPO_ROOT), str(TESTS_DIR), str(LEGACY_DIR)):
    if directory in sys.path:
        sys.path.remove(directory)
    sys.path.insert(0, directory)

from helpers.credentials import create_rgw_user_ocp, delete_rgw_user_ocp, generate_user_id
from helpers.ocp_discovery import (
    discover_rgw_site_config,
    find_ceph_tools_pod,
    get_rgw_endpoint,
    verify_oc_logged_in,
)
from oc_utils import configure_kubeconfig
from rgw_admin import DEFAULT_RGW_REALM, DEFAULT_RGW_ZONE, DEFAULT_RGW_ZONEGROUP

log = logging.getLogger(__name__)


@dataclass
class RgwConfig:
    """Resolved RGW test configuration from pytest CLI options."""

    endpoint: str
    access_key: str
    secret_key: str
    region: str = "us-east-1"
    verify_ssl: bool = False
    ocp_mode: bool = False
    namespace: str = "openshift-storage"
    rgw_zonegroup: str = DEFAULT_RGW_ZONEGROUP
    rgw_zone: str = DEFAULT_RGW_ZONE
    rgw_realm: str = DEFAULT_RGW_REALM
    bucket_prefix: str = "pytest"
    cleanup: bool = True
    pod_name: Optional[str] = None
    secondary_user: Optional[Dict[str, str]] = None
    vault_addr: Optional[str] = None
    vault_token: Optional[str] = None
    vault_key_name: str = "rgw-encryption-key"
    setup_vault_on_ocp: bool = False
    teardown_vault: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OcpSession:
    """OpenShift session context for tests."""

    namespace: str
    pod_name: str
    rgw_zonegroup: str
    rgw_zone: str


def pytest_addoption(parser):
    """Register RGW integration test CLI options."""
    group = parser.getgroup("rgw", "RGW integration test options")

    group.addoption("--rgw-endpoint", help="RGW endpoint URL (alias: --endpoint-url)")
    group.addoption("--endpoint-url", help="Legacy alias for --rgw-endpoint")
    group.addoption("--access-key", help="S3 access key")
    group.addoption("--secret-key", help="S3 secret key")
    group.addoption("--secondary-access-key", help="Secondary user access key")
    group.addoption("--secondary-secret-key", help="Secondary user secret key")
    group.addoption("--region", default="us-east-1", help="AWS region")
    group.addoption("--no-verify-ssl", action="store_true", help="Disable SSL verification")
    group.addoption("--kubeconfig", help="Kubeconfig path for oc commands")
    group.addoption("--rgw-zonegroup", default=DEFAULT_RGW_ZONEGROUP)
    group.addoption("--rgw-zone", default=DEFAULT_RGW_ZONE)
    group.addoption("--rgw-realm", default=DEFAULT_RGW_REALM)
    group.addoption("--ocp-mode", action="store_true", help="Enable OCP auto-discovery")
    group.addoption("--namespace", default="openshift-storage", help="OCP namespace")
    group.addoption("--bucket-prefix", default="pytest", help="Bucket name prefix")
    group.addoption("--no-cleanup", action="store_true", help="Do not clean up test resources")
    group.addoption("--create-user", action="store_true", help="Create ephemeral RGW users in OCP mode")
    group.addoption("--vault-addr", help="Vault server address")
    group.addoption("--vault-token", help="Vault token")
    group.addoption("--vault-key-name", default="rgw-encryption-key")
    group.addoption("--setup-vault-on-ocp", action="store_true")
    group.addoption("--teardown-vault", action="store_true")
    group.addoption("--skip-vault-setup", action="store_true", help="Skip Vault deploy in vault tests")
    group.addoption("--skip-sts-web-identity", action="store_true", help="Skip WebIdentity STS tests")


def _resolve_endpoint(request) -> str:
    endpoint = request.config.getoption("--rgw-endpoint") or request.config.getoption("--endpoint-url")
    if endpoint:
        return endpoint
    if request.config.getoption("--ocp-mode"):
        namespace = request.config.getoption("--namespace")
        discovered = get_rgw_endpoint(namespace)
        if not discovered:
            pytest.fail("Failed to discover RGW endpoint in OCP mode")
        return discovered
    pytest.skip("RGW endpoint required: pass --rgw-endpoint or use --ocp-mode")


@pytest.fixture(scope="session")
def rgw_config(request) -> RgwConfig:
    """Session-scoped resolved RGW configuration."""
    kubeconfig = request.config.getoption("--kubeconfig")
    if kubeconfig:
        configure_kubeconfig(kubeconfig)

    ocp_mode = request.config.getoption("--ocp-mode")
    cleanup = not request.config.getoption("--no-cleanup")

    secondary = None
    sec_ak = request.config.getoption("--secondary-access-key")
    sec_sk = request.config.getoption("--secondary-secret-key")
    if sec_ak and sec_sk:
        secondary = {"user_id": "secondary-user", "access_key": sec_ak, "secret_key": sec_sk}

    return RgwConfig(
        endpoint=_resolve_endpoint(request),
        access_key=request.config.getoption("--access-key") or "",
        secret_key=request.config.getoption("--secret-key") or "",
        region=request.config.getoption("--region"),
        verify_ssl=not request.config.getoption("--no-verify-ssl"),
        ocp_mode=ocp_mode,
        namespace=request.config.getoption("--namespace"),
        rgw_zonegroup=request.config.getoption("--rgw-zonegroup"),
        rgw_zone=request.config.getoption("--rgw-zone"),
        rgw_realm=request.config.getoption("--rgw-realm"),
        bucket_prefix=request.config.getoption("--bucket-prefix"),
        cleanup=cleanup,
        secondary_user=secondary,
        vault_addr=request.config.getoption("--vault-addr"),
        vault_token=request.config.getoption("--vault-token"),
        vault_key_name=request.config.getoption("--vault-key-name"),
        setup_vault_on_ocp=request.config.getoption("--setup-vault-on-ocp"),
        teardown_vault=request.config.getoption("--teardown-vault"),
    )


@pytest.fixture(scope="session")
def ocp_session(request, rgw_config) -> Optional[OcpSession]:
    """OpenShift session with ceph-tools pod when --ocp-mode is set."""
    if not rgw_config.ocp_mode:
        return None

    if not shutil.which("oc"):
        pytest.fail("oc CLI not found in requested OCP mode")

    if not verify_oc_logged_in():
        pytest.fail("oc CLI not logged in for requested OCP mode")

    pod_name, pod_namespace = find_ceph_tools_pod(rgw_config.namespace)
    if not pod_name:
        pytest.fail("Failed to find ceph-tools pod")

    rgw_config.pod_name = pod_name
    rgw_config.namespace = pod_namespace

    if not all((rgw_config.rgw_realm, rgw_config.rgw_zonegroup, rgw_config.rgw_zone)):
        realm, zonegroup, zone = discover_rgw_site_config(pod_name, pod_namespace)
        rgw_config.rgw_realm = rgw_config.rgw_realm or realm
        rgw_config.rgw_zonegroup = rgw_config.rgw_zonegroup or zonegroup
        rgw_config.rgw_zone = rgw_config.rgw_zone or zone
    if not all((rgw_config.rgw_realm, rgw_config.rgw_zonegroup, rgw_config.rgw_zone)):
        pytest.fail("Incomplete RGW site discovery; specify realm, zonegroup, and zone")

    return OcpSession(
        namespace=pod_namespace,
        pod_name=pod_name,
        rgw_zonegroup=rgw_config.rgw_zonegroup,
        rgw_zone=rgw_config.rgw_zone,
    )


@pytest.fixture(scope="session")
def rgw_credentials(request, rgw_config, ocp_session):
    """
    Primary RGW credentials.

    Uses CLI keys when provided; otherwise creates an ephemeral user in OCP mode.
    """
    if rgw_config.access_key and rgw_config.secret_key:
        yield {
            "user_id": "primary-user",
            "access_key": rgw_config.access_key,
            "secret_key": rgw_config.secret_key,
        }
        return

    if not rgw_config.ocp_mode or ocp_session is None:
        pytest.skip("Credentials required: pass --access-key/--secret-key or use --ocp-mode")

    user_id = generate_user_id("pytest-primary")
    user = create_rgw_user_ocp(
        ocp_session.pod_name,
        ocp_session.namespace,
        user_id,
        "Pytest Primary User",
        ocp_session.rgw_zonegroup,
        ocp_session.rgw_zone,
        rgw_realm=rgw_config.rgw_realm,
    )
    if not user:
        pytest.fail("Failed to create primary RGW user")

    rgw_config.access_key = user["access_key"]
    rgw_config.secret_key = user["secret_key"]

    yield user

    if rgw_config.cleanup:
        delete_rgw_user_ocp(
            ocp_session.pod_name,
            ocp_session.namespace,
            user_id,
            ocp_session.rgw_zonegroup,
            ocp_session.rgw_zone,
            rgw_realm=rgw_config.rgw_realm,
        )


@pytest.fixture(scope="session")
def secondary_rgw_credentials(request, rgw_config, ocp_session):
    """Secondary RGW user for cross-user policy tests."""
    if rgw_config.secondary_user:
        yield rgw_config.secondary_user
        return

    if not rgw_config.ocp_mode or ocp_session is None:
        pytest.skip(
            "Secondary user required: pass --secondary-access-key/--secondary-secret-key "
            "or use --ocp-mode"
        )

    user_id = generate_user_id("pytest-secondary")
    user = create_rgw_user_ocp(
        ocp_session.pod_name,
        ocp_session.namespace,
        user_id,
        "Pytest Secondary User",
        ocp_session.rgw_zonegroup,
        ocp_session.rgw_zone,
        rgw_realm=rgw_config.rgw_realm,
    )
    if not user:
        pytest.fail("Failed to create secondary RGW user")

    rgw_config.secondary_user = user
    yield user

    if rgw_config.cleanup:
        delete_rgw_user_ocp(
            ocp_session.pod_name,
            ocp_session.namespace,
            user_id,
            ocp_session.rgw_zonegroup,
            ocp_session.rgw_zone,
            rgw_realm=rgw_config.rgw_realm,
        )


@pytest.fixture(scope="session")
def s3_client(rgw_config, rgw_credentials):
    """Boto3 S3 client for the primary user."""
    boto3 = pytest.importorskip("boto3")
    from botocore.client import Config

    return boto3.client(
        "s3",
        endpoint_url=rgw_config.endpoint,
        aws_access_key_id=rgw_credentials["access_key"],
        aws_secret_access_key=rgw_credentials["secret_key"],
        region_name=rgw_config.region,
        config=Config(signature_version="s3v4"),
        verify=rgw_config.verify_ssl,
    )


@pytest.fixture
def test_bucket(request, rgw_config, s3_client):
    """Function-scoped unique bucket with optional cleanup."""
    name_hash = hashlib.sha1(request.node.name.encode()).hexdigest()[:8]
    suffix = uuid.uuid4().hex[:8]
    prefix = re.sub(r"[^a-z0-9-]", "-", rgw_config.bucket_prefix.lower())[:10].strip("-")
    bucket_name = f"{prefix}-{name_hash}-{suffix}"[:63].rstrip("-")

    s3_client.create_bucket(Bucket=bucket_name)
    yield bucket_name

    if not rgw_config.cleanup:
        return

    try:
        response = s3_client.list_objects_v2(Bucket=bucket_name)
        for obj in response.get("Contents", []):
            s3_client.delete_object(Bucket=bucket_name, Key=obj["Key"])
        s3_client.delete_bucket(Bucket=bucket_name)
    except Exception as exc:
        log.warning("Bucket cleanup failed for %s: %s", bucket_name, exc)


@pytest.fixture(scope="session")
def vault_stack(request, rgw_config, ocp_session):
    """
    Deploy Vault + Agent on OCP for SSE-S3 tests when --setup-vault-on-ocp is set.
    """
    if request.config.getoption("--skip-vault-setup"):
        yield None
        return

    if not rgw_config.setup_vault_on_ocp:
        yield None
        return

    pytest.importorskip("boto3")
    from legacy.test_rgw_sse_s3_vault import OCPVaultManager

    if not rgw_config.ocp_mode or ocp_session is None:
        pytest.skip("Vault OCP setup requires --ocp-mode")

    manager = OCPVaultManager(namespace=rgw_config.namespace)
    vault_info = manager.setup_vault_on_ocp(rgw_config.vault_key_name)
    rgw_config.vault_addr = vault_info.get("vault_addr", rgw_config.vault_addr)
    rgw_config.vault_token = vault_info.get("vault_token", rgw_config.vault_token)

    yield manager

    if rgw_config.teardown_vault:
        manager.teardown()


@pytest.fixture(scope="session")
def keycloak_available(request):
    """Indicate whether Keycloak-backed WebIdentity tests can run."""
    if request.config.getoption("--skip-sts-web-identity"):
        return False
    try:
        from keycloak import Keycloak

        kc = Keycloak()
        return kc is not None
    except Exception:
        return False
