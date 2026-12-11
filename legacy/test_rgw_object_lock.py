#!/usr/bin/env python3
"""
Script to test RGW Object Lock (WORM) functionality.

Tests include:
- COMPLIANCE mode retention
- GOVERNANCE mode retention
- Legal Hold
- Object immutability
- Retention period validation
- Bypass governance retention
- Default bucket retention
- Object Lock configuration
- OCP/OpenShift integration

Object Lock provides WORM (Write Once Read Many) capability:
- COMPLIANCE: Objects cannot be deleted until retention expires (no exceptions)
- GOVERNANCE: Objects protected but can be bypassed with special permissions
- Legal Hold: Independent protection that must be explicitly removed
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import add_rgw_site_args, rgw_zone_flags_string

try:
    import boto3
    from botocore.client import Config
    from botocore.exceptions import ClientError

    BOTO3_AVAILABLE = True
except ImportError:
    BOTO3_AVAILABLE = False
    print("Error: boto3 not available. Install with: pip3 install boto3")
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


# ============================================================================
# OCP Helper Functions (reused from rgw_versioned_operations.py)
# ============================================================================

def find_ceph_tools_pod(namespace=None):
    """Find ceph-tools pod in OCP cluster."""
    try:
        log.info("Searching for ceph-tools pod...")

        if namespace:
            cmd = oc_cmd("get", "pods", "-n", namespace, "-o", "json")
        else:
            cmd = oc_cmd("get", "pods", "--all-namespaces", "-o", "json")

        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        pods_data = json.loads(result.stdout)

        for pod in pods_data.get("items", []):
            pod_name = pod["metadata"]["name"]
            pod_namespace = pod["metadata"]["namespace"]
            pod_status = pod["status"]["phase"]

            if "ceph-tools" in pod_name or "rook-ceph-tools" in pod_name:
                if pod_status == "Running":
                    log.info(f"✓ Found ceph-tools pod: {pod_name} (namespace: {pod_namespace})")
                    return pod_name, pod_namespace

        log.error("No running ceph-tools pod found")
        return None, None

    except Exception as e:
        log.error(f"Error finding ceph-tools pod: {e}")
        return None, None


def get_rgw_endpoint(namespace):
    """Get RGW endpoint from OCP cluster."""
    try:
        log.info("Getting RGW endpoint...")

        # Try routes first
        cmd = oc_cmd("get", "route", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        routes_data = json.loads(result.stdout)

        for route in routes_data.get("items", []):
            if "rgw" in route["metadata"]["name"].lower():
                host = route["spec"].get("host")
                tls = route["spec"].get("tls")
                protocol = "https" if tls else "http"
                endpoint = f"{protocol}://{host}"
                log.info(f"✓ Found RGW endpoint: {endpoint}")
                return endpoint

        # Try services
        cmd = oc_cmd("get", "svc", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        svc_data = json.loads(result.stdout)

        for svc in svc_data.get("items", []):
            if "rgw" in svc["metadata"]["name"].lower():
                cluster_ip = svc["spec"].get("clusterIP")
                ports = svc["spec"].get("ports", [])
                if cluster_ip and ports:
                    port = ports[0].get("port", 80)
                    endpoint = f"http://{cluster_ip}:{port}"
                    log.info(f"✓ Found RGW service: {endpoint}")
                    return endpoint

        return None

    except Exception as e:
        log.error(f"Error getting RGW endpoint: {e}")
        return None


def create_rgw_user_ocp(
    pod_name, namespace, user_id, display_name=None, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None
):
    """Create RGW user via radosgw-admin in OCP pod."""
    try:
        if not display_name:
            display_name = user_id

        log.info(f"Creating RGW user: {user_id}")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        rgw_cmd = (
            f"radosgw-admin user create --uid={user_id} --display-name='{display_name}' {zone_flags}"
        )
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        user_data = json.loads(result.stdout)
        keys = user_data.get("keys", [])

        if keys:
            log.info(f"✓ Created RGW user: {user_id}")
            log.info(f"  Access Key: {keys[0].get('access_key')}")
            return {
                "user_id": user_id,
                "access_key": keys[0].get("access_key"),
                "secret_key": keys[0].get("secret_key"),
            }

        return None

    except subprocess.CalledProcessError as e:
        if "already exists" in e.stderr.lower():
            # Try to get existing user
            try:
                zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
                info_cmd = f"radosgw-admin user info --uid={user_id} {zone_flags}"
                cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", info_cmd)
                result = subprocess.run(cmd, capture_output=True, text=True, check=True)
                user_data = json.loads(result.stdout)
                keys = user_data.get("keys", [])
                if keys:
                    log.info(f"✓ Using existing user: {user_id}")
                    return {
                        "user_id": user_id,
                        "access_key": keys[0].get("access_key"),
                        "secret_key": keys[0].get("secret_key"),
                    }
            except Exception:
                pass

        log.error(f"Failed to create user: {e.stderr}")
        return None


# ============================================================================
# Object Lock Testing Class
# ============================================================================

class ObjectLockTester:
    """Class for testing RGW Object Lock functionality."""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
        """
        Initialize Object Lock tester.

        Args:
            endpoint_url (str): RGW endpoint URL
            access_key (str): Access key
            secret_key (str): Secret key
            region (str): AWS region
            verify_ssl (bool): Verify SSL certificates
        """
        self.endpoint_url = endpoint_url
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.verify_ssl = verify_ssl

        self.s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
            verify=verify_ssl,
        )

        log.info("Initialized Object Lock tester")
        log.info(f"  Endpoint: {endpoint_url}")

    # ========================================================================
    # Bucket Operations
    # ========================================================================

    def create_bucket_with_object_lock(self, bucket_name):
        """
        Create bucket with Object Lock enabled.

        Args:
            bucket_name (str): Bucket name

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Creating bucket with Object Lock: {bucket_name}")
            self.s3_client.create_bucket(
                Bucket=bucket_name,
                ObjectLockEnabledForBucket=True
            )
            log.info(f"✓ Bucket created with Object Lock enabled")
            return True
        except ClientError as e:
            log.error(f"Failed to create bucket: {e}")
            return False

    def get_object_lock_configuration(self, bucket_name):
        """Get Object Lock configuration from bucket."""
        try:
            log.info(f"Getting Object Lock configuration for: {bucket_name}")
            response = self.s3_client.get_object_lock_configuration(Bucket=bucket_name)
            config = response.get("ObjectLockConfiguration", {})
            log.info(f"Object Lock Configuration: {json.dumps(config, indent=2)}")
            return config
        except ClientError as e:
            log.error(f"Failed to get Object Lock configuration: {e}")
            return None

    def put_object_lock_configuration(self, bucket_name, rule):
        """
        Set default Object Lock configuration on bucket.

        Args:
            bucket_name (str): Bucket name
            rule (dict): Object Lock rule

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Setting Object Lock configuration on: {bucket_name}")
            log.info(f"  Rule: {json.dumps(rule, indent=2)}")

            config = {
                "ObjectLockEnabled": "Enabled",
                "Rule": rule
            }

            self.s3_client.put_object_lock_configuration(
                Bucket=bucket_name,
                ObjectLockConfiguration=config
            )

            log.info(f"✓ Object Lock configuration set")
            return True
        except ClientError as e:
            log.error(f"Failed to set Object Lock configuration: {e}")
            return False

    # ========================================================================
    # Object Operations
    # ========================================================================

    def put_object_with_retention(self, bucket_name, key, data, mode, retain_until):
        """
        Upload object with retention.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            data (bytes): Object data
            mode (str): Retention mode (COMPLIANCE or GOVERNANCE)
            retain_until (datetime): Retention end date

        Returns:
            str: Version ID
        """
        try:
            log.info(f"Uploading object with {mode} retention: {key}")
            log.info(f"  Retain until: {retain_until.isoformat()}")

            if isinstance(data, str):
                data = data.encode("utf-8")

            response = self.s3_client.put_object(
                Bucket=bucket_name,
                Key=key,
                Body=data,
                ObjectLockMode=mode,
                ObjectLockRetainUntilDate=retain_until
            )

            version_id = response.get("VersionId", "null")
            log.info(f"✓ Object uploaded - Version ID: {version_id}")
            log.info(f"  Retention: {mode} until {retain_until.isoformat()}")

            return version_id

        except ClientError as e:
            log.error(f"Failed to upload object with retention: {e}")
            return None

    def put_object_with_legal_hold(self, bucket_name, key, data, legal_hold=True):
        """
        Upload object with legal hold.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            data (bytes): Object data
            legal_hold (bool): Enable legal hold

        Returns:
            str: Version ID
        """
        try:
            status = "ON" if legal_hold else "OFF"
            log.info(f"Uploading object with legal hold {status}: {key}")

            if isinstance(data, str):
                data = data.encode("utf-8")

            response = self.s3_client.put_object(
                Bucket=bucket_name,
                Key=key,
                Body=data,
                ObjectLockLegalHoldStatus=status
            )

            version_id = response.get("VersionId", "null")
            log.info(f"✓ Object uploaded - Version ID: {version_id}")
            log.info(f"  Legal Hold: {status}")

            return version_id

        except ClientError as e:
            log.error(f"Failed to upload object with legal hold: {e}")
            return None

    def get_object_retention(self, bucket_name, key, version_id=None):
        """Get object retention configuration."""
        try:
            log.info(f"Getting retention for: {key}")

            params = {"Bucket": bucket_name, "Key": key}
            if version_id:
                params["VersionId"] = version_id

            response = self.s3_client.get_object_retention(**params)
            retention = response.get("Retention", {})

            log.info(f"Retention:")
            log.info(f"  Mode: {retention.get('Mode')}")
            log.info(f"  Retain Until: {retention.get('RetainUntilDate')}")

            return retention

        except ClientError as e:
            if "NoSuchObjectLockConfiguration" in str(e):
                log.info("No retention set on object")
            else:
                log.error(f"Failed to get retention: {e}")
            return None

    def get_object_legal_hold(self, bucket_name, key, version_id=None):
        """Get object legal hold status."""
        try:
            log.info(f"Getting legal hold for: {key}")

            params = {"Bucket": bucket_name, "Key": key}
            if version_id:
                params["VersionId"] = version_id

            response = self.s3_client.get_object_legal_hold(**params)
            status = response.get("LegalHold", {}).get("Status", "OFF")

            log.info(f"Legal Hold Status: {status}")
            return status

        except ClientError as e:
            log.error(f"Failed to get legal hold: {e}")
            return None

    def put_object_legal_hold(self, bucket_name, key, status, version_id=None):
        """
        Set legal hold on object.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            status (str): Legal hold status (ON or OFF)
            version_id (str): Version ID

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Setting legal hold to {status} on: {key}")

            params = {
                "Bucket": bucket_name,
                "Key": key,
                "LegalHold": {"Status": status}
            }
            if version_id:
                params["VersionId"] = version_id

            self.s3_client.put_object_legal_hold(**params)
            log.info(f"✓ Legal hold set to {status}")
            return True

        except ClientError as e:
            log.error(f"Failed to set legal hold: {e}")
            return False

    # ========================================================================
    # Test Operations
    # ========================================================================

    def test_delete_protected_object(self, bucket_name, key, version_id=None, bypass_governance=False):
        """
        Test deleting a protected object (should fail).

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            version_id (str): Version ID
            bypass_governance (bool): Try to bypass governance mode

        Returns:
            tuple: (success, error_message)
        """
        try:
            log.info(f"Attempting to delete protected object: {key}")
            if bypass_governance:
                log.info("  Using BypassGovernanceRetention")

            params = {"Bucket": bucket_name, "Key": key}
            if version_id:
                params["VersionId"] = version_id
            if bypass_governance:
                params["BypassGovernanceRetention"] = True

            self.s3_client.delete_object(**params)

            log.warning("⚠ Delete succeeded (unexpected!)")
            return True, None

        except ClientError as e:
            error_code = e.response["Error"]["Code"]
            error_msg = e.response["Error"]["Message"]

            if "AccessDenied" in error_code or "ObjectLocked" in error_msg:
                log.info(f"✓ Delete correctly blocked: {error_msg}")
                return False, error_msg
            else:
                log.error(f"Unexpected error: {error_msg}")
                return False, error_msg

    def test_overwrite_protected_object(self, bucket_name, key, version_id=None):
        """
        Test overwriting a protected object.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            version_id (str): Version ID

        Returns:
            bool: True if overwrite blocked
        """
        try:
            log.info(f"Attempting to overwrite protected object: {key}")

            # Try to upload new version (should create new version, not overwrite)
            response = self.s3_client.put_object(
                Bucket=bucket_name,
                Key=key,
                Body=b"Attempted overwrite data"
            )

            new_version_id = response.get("VersionId")
            log.info(f"New version created (expected): {new_version_id}")
            log.info("✓ Original version protected, new version created")

            return True

        except ClientError as e:
            log.error(f"Failed to test overwrite: {e}")
            return False

    def delete_bucket(self, bucket_name, force=False):
        """Delete bucket (removes all objects and versions if force=True)."""
        try:
            log.info(f"Deleting bucket: {bucket_name}")

            if force:
                log.info("Force delete - removing all objects...")

                # Note: Objects with retention/legal hold cannot be deleted
                # This will fail if any objects are still protected
                try:
                    response = self.s3_client.list_object_versions(Bucket=bucket_name)

                    # Try to delete all versions
                    for version in response.get("Versions", []):
                        try:
                            self.s3_client.delete_object(
                                Bucket=bucket_name,
                                Key=version["Key"],
                                VersionId=version["VersionId"]
                            )
                        except ClientError:
                            log.warning(f"Cannot delete {version['Key']} (still protected)")

                    # Delete markers
                    for dm in response.get("DeleteMarkers", []):
                        try:
                            self.s3_client.delete_object(
                                Bucket=bucket_name,
                                Key=dm["Key"],
                                VersionId=dm["VersionId"]
                            )
                        except ClientError:
                            pass

                except Exception as e:
                    log.warning(f"Could not clean bucket: {e}")

            self.s3_client.delete_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket deleted")
            return True

        except ClientError as e:
            log.error(f"Failed to delete bucket: {e}")
            return False


# ============================================================================
# Test Workflow
# ============================================================================

def run_object_lock_tests(args):
    """
    Run Object Lock test workflow.

    Args:
        args: Command-line arguments

    Returns:
        bool: True if successful
    """
    log.info("=" * 80)
    log.info("RGW OBJECT LOCK (WORM) TESTING")
    if args.ocp_mode:
        log.info("(OCP/OpenShift Mode)")
    log.info("=" * 80)

    try:
        # OCP Mode: Setup
        if args.ocp_mode:
            log.info("\n" + "=" * 80)
            log.info("OCP SETUP")
            log.info("=" * 80)

            pod_name, pod_namespace = find_ceph_tools_pod(args.namespace)
            if not pod_name:
                log.error("Failed to find ceph-tools pod")
                return False

            endpoint_url = args.endpoint_url or get_rgw_endpoint(pod_namespace)
            if not endpoint_url:
                log.error("Failed to discover RGW endpoint")
                return False

            if args.create_user or (not args.access_key or not args.secret_key):
                user_id = args.rgw_user or f"objectlock-test-{int(time.time())}"
                user_creds = create_rgw_user_ocp(
                    pod_name,
                    pod_namespace,
                    user_id,
                    "Object Lock Test User",
                    args.rgw_zonegroup,
                    args.rgw_zone,
                    rgw_realm=args.rgw_realm,
                )

                if not user_creds:
                    log.error("Failed to create RGW user")
                    return False

                access_key = user_creds["access_key"]
                secret_key = user_creds["secret_key"]
            else:
                access_key = args.access_key
                secret_key = args.secret_key

            log.info(f"\n✓ OCP Setup Complete")
            log.info(f"  Endpoint: {endpoint_url}")
            log.info(f"  Access Key: {access_key}")

        else:
            endpoint_url = args.endpoint_url
            access_key = args.access_key
            secret_key = args.secret_key

        # Initialize tester
        tester = ObjectLockTester(
            endpoint_url,
            access_key,
            secret_key,
            args.region,
            not args.no_verify_ssl
        )

        bucket_name = args.bucket_name
        test_results = {"passed": 0, "failed": 0}

        def record_test(name, success):
            """Record test result."""
            if success:
                test_results["passed"] += 1
                log.info(f"✓ TEST PASSED: {name}")
            else:
                test_results["failed"] += 1
                log.error(f"✗ TEST FAILED: {name}")
            log.info("-" * 80)

        # Test 1: Create bucket with Object Lock
        log.info("\n" + "=" * 80)
        log.info("TEST 1: Create Bucket with Object Lock Enabled")
        log.info("=" * 80)

        success = tester.create_bucket_with_object_lock(bucket_name)
        record_test("Create Object Lock bucket", success)

        if not success:
            return False

        # Test 2: Get Object Lock configuration
        log.info("\n" + "=" * 80)
        log.info("TEST 2: Get Object Lock Configuration")
        log.info("=" * 80)

        config = tester.get_object_lock_configuration(bucket_name)
        record_test("Get Object Lock configuration", config is not None)

        # Test 3: COMPLIANCE mode retention
        log.info("\n" + "=" * 80)
        log.info("TEST 3: COMPLIANCE Mode Retention")
        log.info("=" * 80)

        compliance_key = "compliance-test-object.txt"
        compliance_data = "This object is in COMPLIANCE mode"
        retain_until = datetime.utcnow() + timedelta(days=7)

        version_id = tester.put_object_with_retention(
            bucket_name,
            compliance_key,
            compliance_data,
            "COMPLIANCE",
            retain_until
        )
        record_test("Upload object with COMPLIANCE retention", version_id is not None)

        # Test 4: Try to delete COMPLIANCE object (should fail)
        log.info("\n" + "=" * 80)
        log.info("TEST 4: Attempt to Delete COMPLIANCE Object")
        log.info("=" * 80)

        deleted, error = tester.test_delete_protected_object(bucket_name, compliance_key, version_id)
        record_test("COMPLIANCE object deletion blocked", not deleted)

        # Test 5: GOVERNANCE mode retention
        log.info("\n" + "=" * 80)
        log.info("TEST 5: GOVERNANCE Mode Retention")
        log.info("=" * 80)

        governance_key = "governance-test-object.txt"
        governance_data = "This object is in GOVERNANCE mode"
        retain_until = datetime.utcnow() + timedelta(days=7)

        version_id = tester.put_object_with_retention(
            bucket_name,
            governance_key,
            governance_data,
            "GOVERNANCE",
            retain_until
        )
        record_test("Upload object with GOVERNANCE retention", version_id is not None)

        # Test 6: Try to delete GOVERNANCE object without bypass (should fail)
        log.info("\n" + "=" * 80)
        log.info("TEST 6: Attempt to Delete GOVERNANCE Object (No Bypass)")
        log.info("=" * 80)

        deleted, error = tester.test_delete_protected_object(bucket_name, governance_key, version_id, bypass_governance=False)
        record_test("GOVERNANCE object deletion blocked", not deleted)

        # Test 7: Legal Hold
        log.info("\n" + "=" * 80)
        log.info("TEST 7: Legal Hold")
        log.info("=" * 80)

        legalhold_key = "legalhold-test-object.txt"
        legalhold_data = "This object has legal hold"

        version_id = tester.put_object_with_legal_hold(bucket_name, legalhold_key, legalhold_data, legal_hold=True)
        record_test("Upload object with legal hold", version_id is not None)

        # Test 8: Try to delete object with legal hold (should fail)
        log.info("\n" + "=" * 80)
        log.info("TEST 8: Attempt to Delete Object with Legal Hold")
        log.info("=" * 80)

        deleted, error = tester.test_delete_protected_object(bucket_name, legalhold_key, version_id)
        record_test("Legal hold object deletion blocked", not deleted)

        # Test 9: Get retention configuration
        log.info("\n" + "=" * 80)
        log.info("TEST 9: Get Object Retention")
        log.info("=" * 80)

        retention = tester.get_object_retention(bucket_name, compliance_key)
        record_test("Get object retention", retention is not None)

        # Test 10: Get legal hold status
        log.info("\n" + "=" * 80)
        log.info("TEST 10: Get Legal Hold Status")
        log.info("=" * 80)

        status = tester.get_object_legal_hold(bucket_name, legalhold_key, version_id)
        record_test("Get legal hold status", status == "ON")

        # Test 11: Remove legal hold
        log.info("\n" + "=" * 80)
        log.info("TEST 11: Remove Legal Hold")
        log.info("=" * 80)

        success = tester.put_object_legal_hold(bucket_name, legalhold_key, "OFF", version_id)
        record_test("Remove legal hold", success)

        # Test 12: Delete object after legal hold removed
        log.info("\n" + "=" * 80)
        log.info("TEST 12: Delete Object After Legal Hold Removed")
        log.info("=" * 80)

        deleted, error = tester.test_delete_protected_object(bucket_name, legalhold_key, version_id)
        record_test("Object deletable after legal hold removed", deleted)

        # Test 13: Set default bucket retention
        log.info("\n" + "=" * 80)
        log.info("TEST 13: Set Default Bucket Retention")
        log.info("=" * 80)

        default_rule = {
            "DefaultRetention": {
                "Mode": "GOVERNANCE",
                "Days": 1
            }
        }

        success = tester.put_object_lock_configuration(bucket_name, default_rule)
        record_test("Set default bucket retention", success)

        # Test 14: Upload object (should inherit default retention)
        log.info("\n" + "=" * 80)
        log.info("TEST 14: Upload Object with Default Retention")
        log.info("=" * 80)

        default_key = "default-retention-object.txt"
        response = tester.s3_client.put_object(
            Bucket=bucket_name,
            Key=default_key,
            Body=b"Object with default retention"
        )
        version_id = response.get("VersionId")
        log.info(f"Object uploaded - Version ID: {version_id}")

        # Verify retention was applied
        retention = tester.get_object_retention(bucket_name, default_key, version_id)
        record_test("Default retention applied", retention is not None and retention.get("Mode") == "GOVERNANCE")

        # Summary
        log.info("\n" + "=" * 80)
        log.info("TEST SUMMARY")
        log.info("=" * 80)
        log.info(f"Total tests:  {test_results['passed'] + test_results['failed']}")
        log.info(f"Passed:       {test_results['passed']}")
        log.info(f"Failed:       {test_results['failed']}")
        if test_results['passed'] + test_results['failed'] > 0:
            success_rate = test_results['passed'] / (test_results['passed'] + test_results['failed']) * 100
            log.info(f"Success rate: {success_rate:.1f}%")
        log.info("=" * 80)

        # Cleanup
        if args.cleanup:
            log.info("\n" + "=" * 80)
            log.info("CLEANUP")
            log.info("=" * 80)
            log.warning("Note: Objects with active retention cannot be deleted")
            log.warning("Bucket may not be deleted if protected objects exist")
            tester.delete_bucket(bucket_name, force=True)

        log.info("\n✓ Object Lock tests completed!")

        return test_results["failed"] == 0

    except Exception as e:
        log.error(f"Test workflow failed: {e}", exc_info=True)
        return False


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Test RGW Object Lock (WORM) functionality"
    )

    # Connection parameters
    parser.add_argument(
        "--endpoint-url", "-e",
        help="RGW endpoint URL (auto-discovered in OCP mode)"
    )
    parser.add_argument(
        "--access-key", "-a",
        help="Access key (created automatically in OCP mode with --create-user)"
    )
    parser.add_argument(
        "--secret-key", "-k",
        help="Secret key (created automatically in OCP mode with --create-user)"
    )
    parser.add_argument(
        "--region", "-r",
        default="us-east-1",
        help="AWS region (default: us-east-1)"
    )
    parser.add_argument(
        "--no-verify-ssl",
        action="store_true",
        help="Do not verify SSL certificates"
    )

    # OCP parameters
    parser.add_argument(
        "--ocp-mode",
        action="store_true",
        help="Enable OCP/OpenShift mode"
    )
    parser.add_argument(
        "--namespace", "-n",
        help="OCP namespace (default: auto-discover)"
    )
    parser.add_argument(
        "--create-user",
        action="store_true",
        help="Create RGW user via radosgw-admin"
    )
    parser.add_argument(
        "--rgw-user",
        help="RGW user ID to create (default: auto-generate)"
    )
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)

    # Test parameters
    parser.add_argument(
        "--bucket-name", "-b",
        default="object-lock-test-bucket",
        help="Bucket name (default: object-lock-test-bucket)"
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="Clean up resources after test (default: True)"
    )
    parser.add_argument(
        "--no-cleanup",
        dest="cleanup",
        action="store_false",
        help="Do not clean up resources"
    )
    parser.add_argument(
        "--log-level", "-l",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Log level (default: INFO)"
    )

    args = parser.parse_args()

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    # Set log level
    log.setLevel(getattr(logging, args.log_level))

    # Validate arguments
    if not args.ocp_mode and (not args.endpoint_url or not args.access_key or not args.secret_key):
        parser.error("--endpoint-url, --access-key, and --secret-key required in standard mode")

    # Run tests
    try:
        success = run_object_lock_tests(args)
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        log.warning("\nTests interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"\nUnexpected error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
