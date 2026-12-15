#!/usr/bin/env python3
"""
RGW Lifecycle Policy Testing Script

Tests various S3 lifecycle configurations against Ceph RGW:
- Object expiration
- Non-current version expiration
- Delete marker expiration
- Abort incomplete multipart uploads
- Size-based expiration
- Tag-based expiration
- Prefix-based expiration

Supports both standalone RGW and OpenShift/ODF environments.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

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
    print("Error: boto3 is required. Install with: pip3 install boto3")
    sys.exit(1)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


# ============================================================================
# OCP Helper Functions
# ============================================================================


def find_ceph_tools_pod(namespace=None):
    """Find ceph-tools pod in OpenShift cluster."""
    try:
        log.info("Searching for ceph-tools pod...")

        if namespace:
            cmd = oc_cmd("get", "pods", "-n", namespace, "-o", "json")
        else:
            cmd = oc_cmd("get", "pods", "-A", "-o", "json")

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        pods_data = json.loads(result.stdout)

        for item in pods_data.get("items", []):
            pod_name = item.get("metadata", {}).get("name", "")
            pod_namespace = item.get("metadata", {}).get("namespace", "")

            if "ceph-tools" in pod_name.lower():
                log.info(f"Found ceph-tools pod: {pod_name} in namespace: {pod_namespace}")
                return pod_name, pod_namespace

        log.warning("No ceph-tools pod found")
        return None, None

    except Exception as e:
        log.error(f"Error finding ceph-tools pod: {str(e)}")
        return None, None


def get_rgw_endpoint(namespace):
    """Get RGW endpoint URL from OpenShift routes or services."""
    try:
        log.info(f"Discovering RGW endpoint in namespace: {namespace}")

        # Try routes first
        cmd = oc_cmd("get", "route", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        routes_data = json.loads(result.stdout)

        for item in routes_data.get("items", []):
            route_name = item.get("metadata", {}).get("name", "")
            spec = item.get("spec", {})
            to_name = spec.get("to", {}).get("name", "")

            if "rgw" in route_name.lower() or "rgw" in to_name.lower():
                host = spec.get("host", "")
                tls = spec.get("tls", {})
                protocol = "https" if tls else "http"
                endpoint = f"{protocol}://{host}"
                log.info(f"Found RGW route: {endpoint}")
                return endpoint

        # Try services
        log.info("No route found, checking services...")
        cmd = oc_cmd("get", "svc", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        services_data = json.loads(result.stdout)

        for item in services_data.get("items", []):
            svc_name = item.get("metadata", {}).get("name", "")
            if "rgw" in svc_name.lower():
                spec = item.get("spec", {})
                cluster_ip = spec.get("clusterIP", "")
                ports = spec.get("ports", [])

                if ports and cluster_ip:
                    port = ports[0].get("port", 80)
                    endpoint = f"http://{cluster_ip}:{port}"
                    log.info(f"Found RGW service: {endpoint}")
                    return endpoint

        log.error("No RGW endpoint found")
        return None

    except Exception as e:
        log.error(f"Error getting RGW endpoint: {str(e)}")
        return None


def create_rgw_user_ocp(pod_name, namespace, user_id, display_name, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None):
    """Create RGW user via radosgw-admin in OCP pod."""
    try:
        log.info(f"Creating RGW user '{user_id}' via OCP pod...")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        rgw_cmd = (
            f"radosgw-admin user create --uid={user_id} --display-name='{display_name}' {zone_flags}"
        )
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        user_data = json.loads(result.stdout)

        keys = user_data.get("keys", [])
        if keys:
            access_key = keys[0].get("access_key")
            secret_key = keys[0].get("secret_key")
            log.info(f"User created: {user_id}")
            log.info(f"  Access Key: {access_key}")
            log.info(f"  Secret Key: {secret_key}")
            return {
                "user_id": user_id,
                "access_key": access_key,
                "secret_key": secret_key,
            }

        return None

    except Exception as e:
        log.error(f"Error creating RGW user: {str(e)}")
        return None


# ============================================================================
# Lifecycle Testing Class
# ============================================================================


class LifecycleTester:
    """Test RGW lifecycle policies."""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
        """
        Initialize lifecycle tester.

        Args:
            endpoint_url (str): RGW endpoint URL
            access_key (str): AWS access key
            secret_key (str): AWS secret key
            region (str): AWS region
            verify_ssl (bool): Whether to verify SSL certificates
        """
        self.endpoint_url = endpoint_url
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region

        self.s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
            verify=verify_ssl,
        )

        log.info("Lifecycle tester initialized")

    def create_bucket(self, bucket_name):
        """Create S3 bucket."""
        try:
            log.info(f"Creating bucket: {bucket_name}")
            self.s3_client.create_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket created: {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to create bucket: {e}")
            return False

    def enable_versioning(self, bucket_name):
        """Enable versioning on bucket."""
        try:
            log.info(f"Enabling versioning on bucket: {bucket_name}")
            self.s3_client.put_bucket_versioning(
                Bucket=bucket_name,
                VersioningConfiguration={"Status": "Enabled"}
            )
            log.info(f"✓ Versioning enabled on {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to enable versioning: {e}")
            return False

    def put_object(self, bucket_name, key, data, tags=None):
        """Upload object to bucket."""
        try:
            if isinstance(data, str):
                data = data.encode("utf-8")

            params = {
                "Bucket": bucket_name,
                "Key": key,
                "Body": data,
            }

            if tags:
                # Tags must be URL encoded string
                tag_string = "&".join([f"{k}={v}" for k, v in tags.items()])
                params["Tagging"] = tag_string

            response = self.s3_client.put_object(**params)
            version_id = response.get("VersionId")
            log.info(f"✓ Uploaded: {key} (Version: {version_id})")
            return version_id
        except ClientError as e:
            log.error(f"Failed to upload object {key}: {e}")
            return None

    def delete_object(self, bucket_name, key):
        """Delete object (creates delete marker if versioning enabled)."""
        try:
            response = self.s3_client.delete_object(Bucket=bucket_name, Key=key)
            delete_marker = response.get("DeleteMarker", False)
            version_id = response.get("VersionId")
            log.info(f"✓ Deleted: {key} (Delete Marker: {delete_marker}, Version: {version_id})")
            return True
        except ClientError as e:
            log.error(f"Failed to delete object {key}: {e}")
            return False

    def put_lifecycle_configuration(self, bucket_name, rules):
        """
        Set lifecycle configuration on bucket.

        Args:
            bucket_name (str): Bucket name
            rules (list): List of lifecycle rules

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Setting lifecycle configuration on bucket: {bucket_name}")
            lifecycle_config = {"Rules": rules}

            log.info(f"Lifecycle rules: {json.dumps(rules, indent=2)}")

            self.s3_client.put_bucket_lifecycle_configuration(
                Bucket=bucket_name,
                LifecycleConfiguration=lifecycle_config
            )
            log.info(f"✓ Lifecycle configuration set on {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to set lifecycle configuration: {e}")
            log.error(f"Error details: {e.response}")
            return False

    def get_lifecycle_configuration(self, bucket_name):
        """Get lifecycle configuration from bucket."""
        try:
            log.info(f"Getting lifecycle configuration from bucket: {bucket_name}")
            response = self.s3_client.get_bucket_lifecycle_configuration(Bucket=bucket_name)
            rules = response.get("Rules", [])
            log.info(f"Retrieved {len(rules)} lifecycle rules:")
            for rule in rules:
                log.info(f"  - ID: {rule.get('ID')}, Status: {rule.get('Status')}")
            return rules
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchLifecycleConfiguration":
                log.info("No lifecycle configuration found")
                return []
            log.error(f"Failed to get lifecycle configuration: {e}")
            return None

    def delete_lifecycle_configuration(self, bucket_name):
        """Delete lifecycle configuration from bucket."""
        try:
            log.info(f"Deleting lifecycle configuration from bucket: {bucket_name}")
            self.s3_client.delete_bucket_lifecycle(Bucket=bucket_name)
            log.info(f"✓ Lifecycle configuration deleted from {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to delete lifecycle configuration: {e}")
            return False

    def list_object_versions(self, bucket_name, prefix=""):
        """List all object versions in bucket."""
        try:
            response = self.s3_client.list_object_versions(
                Bucket=bucket_name,
                Prefix=prefix
            )

            versions = response.get("Versions", [])
            delete_markers = response.get("DeleteMarkers", [])

            log.info(f"Bucket {bucket_name} contains:")
            log.info(f"  - {len(versions)} object versions")
            log.info(f"  - {len(delete_markers)} delete markers")

            return {"versions": versions, "delete_markers": delete_markers}
        except ClientError as e:
            log.error(f"Failed to list object versions: {e}")
            return {"versions": [], "delete_markers": []}

    def list_objects(self, bucket_name, prefix=""):
        """List current objects in bucket."""
        try:
            response = self.s3_client.list_objects_v2(
                Bucket=bucket_name,
                Prefix=prefix
            )
            objects = response.get("Contents", [])
            return objects
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchBucket":
                log.error(f"Bucket {bucket_name} does not exist")
            else:
                log.error(f"Failed to list objects: {e}")
            return []

    def cleanup_bucket(self, bucket_name):
        """Delete all objects and delete markers from bucket, then delete bucket."""
        try:
            log.info(f"Cleaning up bucket: {bucket_name}")

            # List and delete all versions
            result = self.list_object_versions(bucket_name)
            versions = result["versions"]
            delete_markers = result["delete_markers"]

            # Delete all versions
            for version in versions:
                key = version["Key"]
                version_id = version["VersionId"]
                self.s3_client.delete_object(
                    Bucket=bucket_name,
                    Key=key,
                    VersionId=version_id
                )
                log.debug(f"Deleted version: {key} ({version_id})")

            # Delete all delete markers
            for marker in delete_markers:
                key = marker["Key"]
                version_id = marker["VersionId"]
                self.s3_client.delete_object(
                    Bucket=bucket_name,
                    Key=key,
                    VersionId=version_id
                )
                log.debug(f"Deleted delete marker: {key} ({version_id})")

            # Delete bucket
            self.s3_client.delete_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket deleted: {bucket_name}")
            return True
        except Exception as e:
            log.error(f"Failed to cleanup bucket: {e}")
            return False


# ============================================================================
# Lifecycle Verification Functions
# ============================================================================


def verify_lifecycle_execution(tester, bucket_name, wait_seconds=60):
    """
    Wait for lifecycle processing and verify results.

    Args:
        tester: LifecycleTester instance
        bucket_name (str): Bucket name
        wait_seconds (int): Seconds to wait for lifecycle processing

    Returns:
        dict: Verification results
    """
    log.info("")
    log.info("=" * 80)
    log.info("LIFECYCLE EXECUTION VERIFICATION")
    log.info("=" * 80)
    log.info(f"Waiting {wait_seconds} seconds for lifecycle processing...")

    # Take snapshot before waiting
    log.info("Taking snapshot of current bucket state...")
    before_result = tester.list_object_versions(bucket_name)
    before_objects = tester.list_objects(bucket_name)

    before_version_count = len(before_result["versions"])
    before_delete_marker_count = len(before_result["delete_markers"])
    before_object_count = len(before_objects)

    log.info(f"Before state:")
    log.info(f"  - Current objects: {before_object_count}")
    log.info(f"  - Total versions: {before_version_count}")
    log.info(f"  - Delete markers: {before_delete_marker_count}")

    # Wait for lifecycle processing
    for i in range(wait_seconds):
        if i % 10 == 0:
            log.info(f"Waiting... {wait_seconds - i} seconds remaining")
        time.sleep(1)

    # Take snapshot after waiting
    log.info("Checking bucket state after wait...")
    after_result = tester.list_object_versions(bucket_name)
    after_objects = tester.list_objects(bucket_name)

    after_version_count = len(after_result["versions"])
    after_delete_marker_count = len(after_result["delete_markers"])
    after_object_count = len(after_objects)

    log.info(f"After state:")
    log.info(f"  - Current objects: {after_object_count}")
    log.info(f"  - Total versions: {after_version_count}")
    log.info(f"  - Delete markers: {after_delete_marker_count}")

    # Analyze changes
    log.info("")
    log.info("=" * 80)
    log.info("LIFECYCLE PROCESSING RESULTS")
    log.info("=" * 80)

    objects_deleted = before_object_count - after_object_count
    versions_deleted = before_version_count - after_version_count
    markers_deleted = before_delete_marker_count - after_delete_marker_count

    lifecycle_executed = (
        objects_deleted != 0 or
        versions_deleted != 0 or
        markers_deleted != 0
    )

    if lifecycle_executed:
        log.info("✓ Lifecycle processing appears to have executed:")
        if objects_deleted > 0:
            log.info(f"  - {objects_deleted} current objects deleted")
        if objects_deleted < 0:
            log.info(f"  - {abs(objects_deleted)} current objects added (delete markers removed)")
        if versions_deleted > 0:
            log.info(f"  - {versions_deleted} object versions deleted")
        if markers_deleted > 0:
            log.info(f"  - {markers_deleted} delete markers removed")
        if markers_deleted < 0:
            log.info(f"  - {abs(markers_deleted)} delete markers added")
    else:
        log.warning("✗ No lifecycle processing detected")
        log.warning("Possible reasons:")
        log.warning("  - Lifecycle processing daemon has not run yet (typically runs daily)")
        log.warning("  - Expiration periods (1 day) have not elapsed")
        log.warning("  - RGW lifecycle processing may be disabled")
        log.warning("  - Objects may not match lifecycle rule filters")

    # Detailed object listing
    log.info("")
    log.info("Current objects in bucket by prefix:")
    prefixes = {}
    for obj in after_objects:
        key = obj["Key"]
        prefix = key.split("-")[0] if "-" in key else "other"
        if prefix not in prefixes:
            prefixes[prefix] = []
        prefixes[prefix].append(key)

    for prefix, keys in sorted(prefixes.items()):
        log.info(f"  {prefix}*: {len(keys)} objects")
        for key in keys[:5]:  # Show first 5
            log.info(f"    - {key}")
        if len(keys) > 5:
            log.info(f"    ... and {len(keys) - 5} more")

    return {
        "lifecycle_executed": lifecycle_executed,
        "objects_deleted": objects_deleted,
        "versions_deleted": versions_deleted,
        "markers_deleted": markers_deleted,
        "before": {
            "objects": before_object_count,
            "versions": before_version_count,
            "delete_markers": before_delete_marker_count,
        },
        "after": {
            "objects": after_object_count,
            "versions": after_version_count,
            "delete_markers": after_delete_marker_count,
        },
    }


# ============================================================================
# Lifecycle Test Cases
# ============================================================================


def test_object_expiration(tester, bucket_name):
    """
    Test basic object expiration.

    Objects expire after N days.
    """
    log.info("=" * 80)
    log.info("TEST 1: Object Expiration")
    log.info("=" * 80)
    log.info("Tests deletion of objects after expiration period")

    try:
        # Upload test objects
        tester.put_object(bucket_name, "expire-test-1.txt", "Object to expire after 1 day")
        tester.put_object(bucket_name, "expire-test-2.txt", "Object to expire after 1 day")

        # Set lifecycle rule: expire objects after 1 day
        rules = [
            {
                "ID": "expire-after-1-day",
                "Status": "Enabled",
                "Filter": {"Prefix": "expire-test-"},
                "Expiration": {"Days": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        # Verify configuration
        retrieved_rules = tester.get_lifecycle_configuration(bucket_name)
        if not retrieved_rules:
            log.error("Failed to retrieve lifecycle configuration")
            return False

        log.info("✓ Object expiration rule configured")
        log.info("NOTE: Objects will expire after 1 day. RGW lifecycle processing runs periodically.")
        return True

    except Exception as e:
        log.error(f"Object expiration test failed: {e}")
        return False


def test_noncurrent_version_expiration(tester, bucket_name):
    """
    Test non-current version expiration.

    Non-current versions expire after N days.
    """
    log.info("=" * 80)
    log.info("TEST 2: Non-Current Version Expiration")
    log.info("=" * 80)
    log.info("Tests deletion of non-current object versions")

    try:
        # Enable versioning
        if not tester.enable_versioning(bucket_name):
            return False

        # Upload object multiple times to create versions
        key = "versioned-object.txt"
        tester.put_object(bucket_name, key, "Version 1")
        time.sleep(1)
        tester.put_object(bucket_name, key, "Version 2")
        time.sleep(1)
        tester.put_object(bucket_name, key, "Version 3")

        # List versions
        result = tester.list_object_versions(bucket_name, prefix="versioned-")
        log.info(f"Created {len(result['versions'])} versions")

        # Set lifecycle rule: delete non-current versions after 1 day
        rules = [
            {
                "ID": "expire-noncurrent-versions",
                "Status": "Enabled",
                "Filter": {"Prefix": "versioned-"},
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Non-current version expiration rule configured")
        log.info("NOTE: Non-current versions will expire after 1 day")
        return True

    except Exception as e:
        log.error(f"Non-current version expiration test failed: {e}")
        return False


def test_delete_marker_expiration(tester, bucket_name):
    """
    Test expired delete marker expiration.

    Delete markers with no non-current versions are removed.
    """
    log.info("=" * 80)
    log.info("TEST 3: Delete Marker Expiration")
    log.info("=" * 80)
    log.info("Tests cleanup of expired delete markers")

    try:
        # Enable versioning
        if not tester.enable_versioning(bucket_name):
            return False

        # Upload and delete objects to create delete markers
        key = "delete-marker-test.txt"
        tester.put_object(bucket_name, key, "Object to delete")
        tester.delete_object(bucket_name, key)  # Creates delete marker

        # List to verify delete marker
        result = tester.list_object_versions(bucket_name, prefix="delete-marker-")
        log.info(f"Created {len(result['delete_markers'])} delete markers")

        # Set lifecycle rule: expire delete markers
        rules = [
            {
                "ID": "expire-delete-markers",
                "Status": "Enabled",
                "Filter": {"Prefix": "delete-marker-"},
                "Expiration": {
                    "ExpiredObjectDeleteMarker": True
                },
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Delete marker expiration rule configured")
        log.info("NOTE: Expired delete markers will be removed after non-current versions expire")
        return True

    except Exception as e:
        log.error(f"Delete marker expiration test failed: {e}")
        return False


def test_abort_incomplete_multipart(tester, bucket_name):
    """
    Test abort incomplete multipart uploads.

    Incomplete multipart uploads are aborted after N days.
    """
    log.info("=" * 80)
    log.info("TEST 4: Abort Incomplete Multipart Uploads")
    log.info("=" * 80)
    log.info("Tests cleanup of incomplete multipart uploads")

    try:
        # Set lifecycle rule: abort incomplete multipart uploads after 1 day
        rules = [
            {
                "ID": "abort-incomplete-multipart",
                "Status": "Enabled",
                "Filter": {"Prefix": ""},
                "AbortIncompleteMultipartUpload": {
                    "DaysAfterInitiation": 1
                },
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Abort incomplete multipart upload rule configured")
        log.info("NOTE: Incomplete multipart uploads will be aborted after 1 day")
        return True

    except Exception as e:
        log.error(f"Abort incomplete multipart test failed: {e}")
        return False


def test_size_based_expiration(tester, bucket_name):
    """
    Test object expiration based on size filter.

    Objects matching size criteria expire after N days.
    """
    log.info("=" * 80)
    log.info("TEST 5: Size-Based Expiration")
    log.info("=" * 80)
    log.info("Tests expiration of objects based on size filters")

    try:
        # Upload objects of different sizes
        small_data = "Small object" * 10  # < 1 KB
        large_data = "Large object" * 1000  # > 1 KB

        tester.put_object(bucket_name, "size-test-small.txt", small_data)
        tester.put_object(bucket_name, "size-test-large.txt", large_data)

        log.info(f"Small object size: ~{len(small_data)} bytes")
        log.info(f"Large object size: ~{len(large_data)} bytes")

        # Set lifecycle rule: expire objects larger than 500 bytes after 1 day
        rules = [
            {
                "ID": "expire-large-objects",
                "Status": "Enabled",
                "Filter": {
                    "And": {
                        "Prefix": "size-test-",
                        "ObjectSizeGreaterThan": 500,
                    }
                },
                "Expiration": {"Days": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Size-based expiration rule configured")
        log.info("NOTE: Objects > 500 bytes will expire after 1 day")
        return True

    except Exception as e:
        log.error(f"Size-based expiration test failed: {e}")
        return False


def test_tag_based_expiration(tester, bucket_name):
    """
    Test object expiration based on tags.

    Objects with specific tags expire after N days.
    """
    log.info("=" * 80)
    log.info("TEST 6: Tag-Based Expiration")
    log.info("=" * 80)
    log.info("Tests expiration of objects based on tags")

    try:
        # Upload objects with different tags
        tester.put_object(
            bucket_name,
            "tag-test-expire.txt",
            "Object with expire tag",
            tags={"lifecycle": "expire", "retention": "short"}
        )
        tester.put_object(
            bucket_name,
            "tag-test-keep.txt",
            "Object with keep tag",
            tags={"lifecycle": "keep", "retention": "long"}
        )

        # Set lifecycle rule: expire objects with specific tag after 1 day
        rules = [
            {
                "ID": "expire-tagged-objects",
                "Status": "Enabled",
                "Filter": {
                    "And": {
                        "Prefix": "tag-test-",
                        "Tags": [
                            {"Key": "lifecycle", "Value": "expire"}
                        ]
                    }
                },
                "Expiration": {"Days": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Tag-based expiration rule configured")
        log.info("NOTE: Objects tagged with lifecycle=expire will expire after 1 day")
        return True

    except Exception as e:
        log.error(f"Tag-based expiration test failed: {e}")
        return False


def test_prefix_based_expiration(tester, bucket_name):
    """
    Test object expiration based on prefix.

    Objects with specific prefix expire after N days.
    """
    log.info("=" * 80)
    log.info("TEST 7: Prefix-Based Expiration")
    log.info("=" * 80)
    log.info("Tests expiration of objects based on key prefix")

    try:
        # Upload objects with different prefixes
        tester.put_object(bucket_name, "temp/file1.txt", "Temporary file 1")
        tester.put_object(bucket_name, "temp/file2.txt", "Temporary file 2")
        tester.put_object(bucket_name, "permanent/file1.txt", "Permanent file 1")

        # Set lifecycle rule: expire objects in temp/ after 1 day
        rules = [
            {
                "ID": "expire-temp-files",
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Expiration": {"Days": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        log.info("✓ Prefix-based expiration rule configured")
        log.info("NOTE: Objects with prefix 'temp/' will expire after 1 day")
        return True

    except Exception as e:
        log.error(f"Prefix-based expiration test failed: {e}")
        return False


def test_multiple_lifecycle_rules(tester, bucket_name):
    """
    Test multiple lifecycle rules on same bucket.

    Multiple rules with different filters and actions.
    """
    log.info("=" * 80)
    log.info("TEST 8: Multiple Lifecycle Rules")
    log.info("=" * 80)
    log.info("Tests multiple lifecycle rules working together")

    try:
        # Enable versioning
        if not tester.enable_versioning(bucket_name):
            return False

        # Upload test objects
        tester.put_object(bucket_name, "logs/access.log", "Access log data")
        tester.put_object(bucket_name, "data/important.csv", "Important data")
        tester.put_object(bucket_name, "temp/scratch.txt", "Temporary scratch file")

        # Set multiple lifecycle rules
        rules = [
            {
                "ID": "expire-logs-7-days",
                "Status": "Enabled",
                "Filter": {"Prefix": "logs/"},
                "Expiration": {"Days": 7},
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
            },
            {
                "ID": "expire-temp-1-day",
                "Status": "Enabled",
                "Filter": {"Prefix": "temp/"},
                "Expiration": {"Days": 1},
            },
            {
                "ID": "expire-data-noncurrent-30-days",
                "Status": "Enabled",
                "Filter": {"Prefix": "data/"},
                "NoncurrentVersionExpiration": {"NoncurrentDays": 30},
            },
            {
                "ID": "abort-multipart-uploads",
                "Status": "Enabled",
                "Filter": {"Prefix": ""},
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
            },
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        # Verify all rules were set
        retrieved_rules = tester.get_lifecycle_configuration(bucket_name)
        if len(retrieved_rules) != len(rules):
            log.error(f"Expected {len(rules)} rules, got {len(retrieved_rules)}")
            return False

        log.info("✓ Multiple lifecycle rules configured successfully")
        log.info(f"  - {len(rules)} rules active")
        return True

    except Exception as e:
        log.error(f"Multiple lifecycle rules test failed: {e}")
        return False


def test_lifecycle_rule_disable(tester, bucket_name):
    """
    Test disabling lifecycle rules.

    Rules can be disabled without deleting them.
    """
    log.info("=" * 80)
    log.info("TEST 9: Disable Lifecycle Rules")
    log.info("=" * 80)
    log.info("Tests disabling lifecycle rules")

    try:
        # Set lifecycle rule in disabled state
        rules = [
            {
                "ID": "disabled-rule",
                "Status": "Disabled",
                "Filter": {"Prefix": "test/"},
                "Expiration": {"Days": 1},
            },
            {
                "ID": "enabled-rule",
                "Status": "Enabled",
                "Filter": {"Prefix": "active/"},
                "Expiration": {"Days": 1},
            },
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        # Verify rules
        retrieved_rules = tester.get_lifecycle_configuration(bucket_name)
        disabled_rule = next((r for r in retrieved_rules if r["ID"] == "disabled-rule"), None)
        enabled_rule = next((r for r in retrieved_rules if r["ID"] == "enabled-rule"), None)

        if disabled_rule and disabled_rule["Status"] == "Disabled":
            log.info("✓ Disabled rule verified")
        else:
            log.error("Failed to verify disabled rule")
            return False

        if enabled_rule and enabled_rule["Status"] == "Enabled":
            log.info("✓ Enabled rule verified")
        else:
            log.error("Failed to verify enabled rule")
            return False

        log.info("✓ Lifecycle rule disable/enable test passed")
        return True

    except Exception as e:
        log.error(f"Lifecycle rule disable test failed: {e}")
        return False


def test_delete_lifecycle_config(tester, bucket_name):
    """
    Test deleting entire lifecycle configuration.

    All lifecycle rules can be removed at once.
    """
    log.info("=" * 80)
    log.info("TEST 10: Delete Lifecycle Configuration")
    log.info("=" * 80)
    log.info("Tests removing all lifecycle rules")

    try:
        # Set lifecycle rules
        rules = [
            {
                "ID": "test-rule",
                "Status": "Enabled",
                "Filter": {"Prefix": "test/"},
                "Expiration": {"Days": 1},
            }
        ]

        if not tester.put_lifecycle_configuration(bucket_name, rules):
            return False

        # Verify rule exists
        retrieved_rules = tester.get_lifecycle_configuration(bucket_name)
        if not retrieved_rules:
            log.error("Failed to verify lifecycle configuration")
            return False

        # Delete lifecycle configuration
        if not tester.delete_lifecycle_configuration(bucket_name):
            return False

        # Verify deletion
        retrieved_rules = tester.get_lifecycle_configuration(bucket_name)
        if retrieved_rules is not None and len(retrieved_rules) == 0:
            log.info("✓ Lifecycle configuration deleted successfully")
            return True
        else:
            log.error("Lifecycle configuration still exists after deletion")
            return False

    except Exception as e:
        log.error(f"Delete lifecycle configuration test failed: {e}")
        return False


# ============================================================================
# Main Workflow
# ============================================================================


def run_tests(args):
    """
    Run lifecycle tests.

    Args:
        args: Parsed command-line arguments

    Returns:
        int: Exit code (0 = success)
    """
    # OCP Mode
    if args.ocp_mode:
        log.info("=" * 80)
        log.info("OCP Mode: Auto-discovering RGW endpoint")
        log.info("=" * 80)

        try:
            subprocess.run(oc_cmd("whoami"), capture_output=True, check=True, timeout=10)
            log.info(f"✓ Logged into OCP as: {subprocess.run(oc_cmd('whoami'), capture_output=True, text=True).stdout.strip()}")
        except:
            log.error("OC CLI not found or not logged in")
            return 1

        pod_name, namespace = find_ceph_tools_pod(args.namespace)
        if not pod_name:
            log.error("Failed to find ceph-tools pod")
            return 1

        endpoint = args.endpoint_url or get_rgw_endpoint(namespace)
        if not endpoint:
            log.error("Failed to discover RGW endpoint")
            return 1

        args.endpoint_url = endpoint
        args.namespace = namespace

        if args.create_user:
            import random
            import string
            user_id = args.rgw_user or f"lifecycle-test-{''.join(random.choices(string.ascii_lowercase + string.digits, k=8))}"
            user = create_rgw_user_ocp(
                pod_name, namespace, user_id, "Lifecycle Test User", args.rgw_zonegroup, args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )
            if not user:
                log.error("Failed to create RGW user")
                return 1
            args.access_key = user["access_key"]
            args.secret_key = user["secret_key"]

        log.info("=" * 80)
        log.info("OCP Configuration:")
        log.info(f"  Namespace: {namespace}")
        log.info(f"  Endpoint: {args.endpoint_url}")
        log.info("=" * 80)

    # Create tester
    tester = LifecycleTester(
        args.endpoint_url,
        args.access_key,
        args.secret_key,
        args.region,
        not args.no_verify_ssl,
    )

    # Create test bucket
    bucket_name = args.bucket_name
    log.info("=" * 80)
    log.info(f"Creating test bucket: {bucket_name}")
    log.info("=" * 80)

    if not tester.create_bucket(bucket_name):
        log.error("Failed to create test bucket")
        return 1

    # Run tests
    test_results = []

    # If verifying lifecycle execution, keep all policies active
    delete_between_tests = not args.verify_execution

    try:
        test_results.append(("Object Expiration", test_object_expiration(tester, bucket_name)))

        # Clean bucket before next test (unless verifying execution)
        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Non-Current Version Expiration", test_noncurrent_version_expiration(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Delete Marker Expiration", test_delete_marker_expiration(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Abort Incomplete Multipart", test_abort_incomplete_multipart(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Size-Based Expiration", test_size_based_expiration(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Tag-Based Expiration", test_tag_based_expiration(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Prefix-Based Expiration", test_prefix_based_expiration(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Multiple Lifecycle Rules", test_multiple_lifecycle_rules(tester, bucket_name)))

        if delete_between_tests:
            tester.delete_lifecycle_configuration(bucket_name)

        test_results.append(("Disable Lifecycle Rules", test_lifecycle_rule_disable(tester, bucket_name)))

        if not args.verify_execution:
            # Only run delete config test if not verifying execution
            test_results.append(("Delete Lifecycle Configuration", test_delete_lifecycle_config(tester, bucket_name)))

    except Exception as e:
        log.error(f"Test execution failed: {e}")
        import traceback
        log.error(traceback.format_exc())

    # Verify lifecycle execution if requested
    verification_result = None
    if args.verify_execution:
        log.info("")
        log.info("=" * 80)
        log.info("All lifecycle policies have been configured.")
        log.info("Now verifying if lifecycle processing executes...")
        log.info("=" * 80)

        verification_result = verify_lifecycle_execution(tester, bucket_name, args.wait_seconds)

        # Add verification result to test results
        test_results.append((
            "Lifecycle Execution Verification",
            verification_result["lifecycle_executed"]
        ))

    # Test summary
    log.info("")
    log.info("=" * 80)
    log.info("TEST SUMMARY")
    log.info("=" * 80)

    passed = sum(1 for _, result in test_results if result)
    total = len(test_results)

    for test_name, result in test_results:
        status = "✓ PASSED" if result else "✗ FAILED"
        log.info(f"{status}: {test_name}")

    log.info("=" * 80)
    log.info(f"Total: {passed}/{total} tests passed")
    log.info("=" * 80)

    # Cleanup
    if not args.no_cleanup:
        log.info("Cleaning up test bucket...")
        tester.cleanup_bucket(bucket_name)

    if passed == total:
        log.info("✓ All lifecycle tests passed!")
        return 0
    else:
        log.error(f"✗ {total - passed} test(s) failed")
        return 1


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Test RGW Lifecycle Policies",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # OCP mode with auto-discovery
  %(prog)s --ocp-mode --create-user

  # Standard mode
  %(prog)s --endpoint-url http://rgw:8080 \\
           --access-key KEY --secret-key SECRET \\
           --bucket-name lifecycle-test

  # OCP mode with lifecycle execution verification (waits 60 seconds)
  %(prog)s --ocp-mode --create-user \\
           --namespace openshift-storage \\
           --verify-execution

  # Verify execution with custom wait time (120 seconds)
  %(prog)s --ocp-mode --create-user \\
           --verify-execution \\
           --wait-seconds 120 \\
           --no-cleanup
        """,
    )

    # OCP options
    parser.add_argument("--ocp-mode", action="store_true", help="Enable OCP mode")
    parser.add_argument("--create-user", action="store_true", help="Create RGW user")
    parser.add_argument("--rgw-user", help="RGW user ID")
    parser.add_argument("--namespace", "-n", help="OCP namespace")
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)

    # Connection options
    parser.add_argument("--endpoint-url", "-e", help="RGW endpoint URL")
    parser.add_argument("--access-key", "-a", help="Access key")
    parser.add_argument("--secret-key", "-k", help="Secret key")
    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region")
    parser.add_argument("--no-verify-ssl", action="store_true", help="Disable SSL verification")

    # Test options
    parser.add_argument(
        "--bucket-name",
        "-b",
        default="lifecycle-test-bucket",
        help="Test bucket name (default: lifecycle-test-bucket)",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Do not cleanup test resources",
    )
    parser.add_argument(
        "--verify-execution",
        action="store_true",
        help="Wait and verify if lifecycle policies actually execute (waits 60 seconds by default)",
    )
    parser.add_argument(
        "--wait-seconds",
        type=int,
        default=60,
        help="Seconds to wait for lifecycle processing when --verify-execution is enabled (default: 60)",
    )

    # Logging
    parser.add_argument(
        "--log-level",
        "-l",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Log level",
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
    if not args.ocp_mode:
        if not args.endpoint_url or not args.access_key or not args.secret_key:
            parser.error(
                "--endpoint-url, --access-key, and --secret-key are required "
                "(or use --ocp-mode --create-user)"
            )

    # Run tests
    try:
        exit_code = run_tests(args)
        sys.exit(exit_code)
    except KeyboardInterrupt:
        log.warning("Tests interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"Unexpected error: {e}")
        import traceback
        log.error(traceback.format_exc())
        sys.exit(1)


if __name__ == "__main__":
    main()
