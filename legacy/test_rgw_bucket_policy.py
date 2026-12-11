#!/usr/bin/env python3
"""
RGW Bucket Policy Testing Script

Tests various S3 bucket policy configurations against Ceph RGW:
- Public read access
- Public write access
- Cross-user access (non-owner put/delete)
- Allow all users to get objects
- Deny specific operations
- Prefix-based access control
- Resource-based policies
- Principal-based policies

Supports both standalone RGW and OpenShift/ODF environments.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import add_rgw_site_args, rgw_zone_flags_string

try:
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.exceptions import ClientError, NoCredentialsError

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
# Bucket Policy Testing Class
# ============================================================================


class BucketPolicyTester:
    """Test RGW bucket policies."""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=False):
        """
        Initialize bucket policy tester.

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
            verify=False,
        )

        log.info("Bucket policy tester initialized")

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

    def put_object(self, bucket_name, key, data):
        """Upload object to bucket."""
        try:
            if isinstance(data, str):
                data = data.encode("utf-8")

            self.s3_client.put_object(Bucket=bucket_name, Key=key, Body=data)
            log.info(f"✓ Uploaded: {key}")
            return True
        except ClientError as e:
            log.error(f"Failed to upload object {key}: {e}")
            return False

    def get_object(self, bucket_name, key):
        """Download object from bucket."""
        try:
            response = self.s3_client.get_object(Bucket=bucket_name, Key=key)
            data = response["Body"].read()
            log.info(f"✓ Downloaded: {key} ({len(data)} bytes)")
            return data
        except ClientError as e:
            log.error(f"Failed to download object {key}: {e}")
            return None

    def delete_object(self, bucket_name, key):
        """Delete object from bucket."""
        try:
            self.s3_client.delete_object(Bucket=bucket_name, Key=key)
            log.info(f"✓ Deleted: {key}")
            return True
        except ClientError as e:
            log.error(f"Failed to delete object {key}: {e}")
            return False

    def list_objects(self, bucket_name):
        """List objects in bucket."""
        try:
            response = self.s3_client.list_objects_v2(Bucket=bucket_name)
            objects = response.get("Contents", [])
            log.info(f"✓ Listed {len(objects)} objects in {bucket_name}")
            return objects
        except ClientError as e:
            log.error(f"Failed to list objects: {e}")
            return None

    def put_bucket_policy(self, bucket_name, policy):
        """
        Set bucket policy.

        Args:
            bucket_name (str): Bucket name
            policy (dict): Policy document

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Setting bucket policy on: {bucket_name}")
            policy_json = json.dumps(policy)
            log.debug(f"Policy: {json.dumps(policy, indent=2)}")

            self.s3_client.put_bucket_policy(
                Bucket=bucket_name,
                Policy=policy_json
            )
            log.info(f"✓ Bucket policy set on {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to set bucket policy: {e}")
            log.error(f"Error details: {e.response}")
            return False

    def get_bucket_policy(self, bucket_name):
        """Get bucket policy."""
        try:
            log.info(f"Getting bucket policy from: {bucket_name}")
            response = self.s3_client.get_bucket_policy(Bucket=bucket_name)
            policy = json.loads(response["Policy"])
            log.info(f"Retrieved bucket policy with {len(policy.get('Statement', []))} statements")
            return policy
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchBucketPolicy":
                log.info("No bucket policy found")
                return None
            log.error(f"Failed to get bucket policy: {e}")
            return None

    def delete_bucket_policy(self, bucket_name):
        """Delete bucket policy."""
        try:
            log.info(f"Deleting bucket policy from: {bucket_name}")
            self.s3_client.delete_bucket_policy(Bucket=bucket_name)
            log.info(f"✓ Bucket policy deleted from {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to delete bucket policy: {e}")
            return False

    def cleanup_bucket(self, bucket_name):
        """Delete all objects and bucket."""
        try:
            log.info(f"Cleaning up bucket: {bucket_name}")

            # Delete all objects
            response = self.s3_client.list_objects_v2(Bucket=bucket_name)
            objects = response.get("Contents", [])

            for obj in objects:
                key = obj["Key"]
                self.s3_client.delete_object(Bucket=bucket_name, Key=key)
                log.debug(f"Deleted object: {key}")

            # Delete bucket
            self.s3_client.delete_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket deleted: {bucket_name}")
            return True
        except Exception as e:
            log.error(f"Failed to cleanup bucket: {e}")
            return False


def create_s3_client(endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
    """Create boto3 S3 client."""
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(signature_version="s3v4"),
        verify=False,
    )


def create_anonymous_client(endpoint_url, region="us-east-1", verify_ssl=True):
    """Create anonymous S3 client (no credentials)."""
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=region,
        config=Config(signature_version=UNSIGNED),
        verify=verify_ssl,
    )


# ============================================================================
# Bucket Policy Test Cases
# ============================================================================


def test_public_read_policy(tester, bucket_name, endpoint_url, verify_ssl):
    """
    Test bucket policy for public read access.

    Allows anonymous users to read objects.
    """
    log.info("=" * 80)
    log.info("TEST 1: Public Read Access")
    log.info("=" * 80)
    log.info("Tests allowing anonymous users to read objects")

    try:
        # Upload test object
        test_key = "public-read-test.txt"
        test_data = "This object should be publicly readable"
        if not tester.put_object(bucket_name, test_key, test_data):
            return False

        # Set public read policy
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "PublicReadGetObject",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Test with anonymous client
        log.info("Testing anonymous read access...")
        anon_client = create_anonymous_client(endpoint_url, tester.region, verify_ssl)

        try:
            response = anon_client.get_object(Bucket=bucket_name, Key=test_key)
            data = response["Body"].read()
            log.info(f"✓ Anonymous user successfully read object: {test_key}")
            log.info(f"  Data: {data.decode('utf-8')[:50]}...")
            return True
        except ClientError as e:
            log.error(f"✗ Anonymous user failed to read object: {e}")
            return False

    except Exception as e:
        log.error(f"Public read policy test failed: {e}")
        return False


def test_public_write_policy(tester, bucket_name, endpoint_url, verify_ssl):
    """
    Test bucket policy for public write access.

    Allows anonymous users to write objects.
    """
    log.info("=" * 80)
    log.info("TEST 2: Public Write Access")
    log.info("=" * 80)
    log.info("Tests allowing anonymous users to write objects")

    try:
        # Set public write policy
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "PublicWritePutObject",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:PutObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Test with anonymous client
        log.info("Testing anonymous write access...")
        anon_client = create_anonymous_client(endpoint_url, tester.region, verify_ssl)

        test_key = "public-write-test.txt"
        test_data = b"This object was written by anonymous user"

        try:
            anon_client.put_object(Bucket=bucket_name, Key=test_key, Body=test_data)
            log.info(f"✓ Anonymous user successfully wrote object: {test_key}")

            # Verify object was created
            objects = tester.list_objects(bucket_name)
            if any(obj["Key"] == test_key for obj in objects):
                log.info(f"✓ Verified object exists in bucket")
                return True
            else:
                log.error(f"✗ Object not found in bucket after write")
                return False

        except ClientError as e:
            log.error(f"✗ Anonymous user failed to write object: {e}")
            return False

    except Exception as e:
        log.error(f"Public write policy test failed: {e}")
        return False


def test_cross_user_access(tester, bucket_name, secondary_user):
    """
    Test bucket policy allowing non-owner put/delete operations.

    Allows specific user to put and delete objects.
    """
    log.info("=" * 80)
    log.info("TEST 3: Cross-User Put/Delete Access")
    log.info("=" * 80)
    log.info("Tests allowing non-owner user to put/delete objects")

    try:
        # Set policy allowing secondary user to put/delete
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowSecondaryUserPutDelete",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": [
                        "s3:PutObject",
                        "s3:DeleteObject"
                    ],
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Create client for secondary user
        log.info(f"Testing access as secondary user: {secondary_user['user_id']}")
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        # Test put operation
        test_key = "cross-user-test.txt"
        test_data = b"Object created by secondary user"

        try:
            secondary_client.put_object(Bucket=bucket_name, Key=test_key, Body=test_data)
            log.info(f"✓ Secondary user successfully put object: {test_key}")
        except ClientError as e:
            log.error(f"✗ Secondary user failed to put object: {e}")
            return False

        # Verify object exists
        objects = tester.list_objects(bucket_name)
        if not any(obj["Key"] == test_key for obj in objects):
            log.error(f"✗ Object not found after secondary user put")
            return False

        # Test delete operation
        try:
            secondary_client.delete_object(Bucket=bucket_name, Key=test_key)
            log.info(f"✓ Secondary user successfully deleted object: {test_key}")
        except ClientError as e:
            log.error(f"✗ Secondary user failed to delete object: {e}")
            return False

        # Verify object was deleted
        objects = tester.list_objects(bucket_name)
        if any(obj["Key"] == test_key for obj in objects):
            log.error(f"✗ Object still exists after secondary user delete")
            return False

        log.info("✓ Cross-user put/delete access test passed")
        return True

    except Exception as e:
        log.error(f"Cross-user access test failed: {e}")
        return False


def test_allow_all_users_get(tester, bucket_name, secondary_user):
    """
    Test bucket policy allowing all authenticated users to get objects.

    Any authenticated user can read objects.
    """
    log.info("=" * 80)
    log.info("TEST 4: Allow All Authenticated Users to Get Objects")
    log.info("=" * 80)
    log.info("Tests allowing any authenticated user to read objects")

    try:
        # Upload test object as bucket owner
        test_key = "all-users-get-test.txt"
        test_data = "This object can be read by all authenticated users"
        if not tester.put_object(bucket_name, test_key, test_data):
            return False

        # Set policy allowing all authenticated users to get objects
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowAllAuthenticatedUsersGet",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": "*"
                    },
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Test with secondary user
        log.info(f"Testing read access as secondary user: {secondary_user['user_id']}")
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        try:
            response = secondary_client.get_object(Bucket=bucket_name, Key=test_key)
            data = response["Body"].read()
            log.info(f"✓ Secondary user successfully read object: {test_key}")
            log.info(f"  Data: {data.decode('utf-8')[:50]}...")
            return True
        except ClientError as e:
            log.error(f"✗ Secondary user failed to read object: {e}")
            return False

    except Exception as e:
        log.error(f"Allow all users get test failed: {e}")
        return False


def test_deny_delete_policy(tester, bucket_name, secondary_user):
    """
    Test bucket policy denying delete operations.

    Explicitly deny delete operations for all users.
    """
    log.info("=" * 80)
    log.info("TEST 5: Deny Delete Operations")
    log.info("=" * 80)
    log.info("Tests explicitly denying delete operations")

    try:
        # Upload test object
        test_key = "deny-delete-test.txt"
        test_data = "This object cannot be deleted"
        if not tester.put_object(bucket_name, test_key, test_data):
            return False

        # Set policy denying delete operations
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowPutObject",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:PutObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                },
                {
                    "Sid": "DenyDeleteObject",
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:DeleteObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Test delete operation (should fail)
        log.info("Testing delete operation (should be denied)...")
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        try:
            secondary_client.delete_object(Bucket=bucket_name, Key=test_key)
            log.error(f"✗ Delete operation succeeded (should have been denied)")
            return False
        except ClientError as e:
            if e.response["Error"]["Code"] == "AccessDenied":
                log.info(f"✓ Delete operation correctly denied")
                return True
            else:
                log.error(f"✗ Unexpected error: {e}")
                return False

    except Exception as e:
        log.error(f"Deny delete policy test failed: {e}")
        return False


def test_prefix_based_access(tester, bucket_name, secondary_user):
    """
    Test bucket policy with prefix-based access control.

    Allow access to objects with specific prefix only.
    """
    log.info("=" * 80)
    log.info("TEST 6: Prefix-Based Access Control")
    log.info("=" * 80)
    log.info("Tests limiting access to objects with specific prefix")

    try:
        # Upload test objects with different prefixes
        allowed_key = "public/allowed-file.txt"
        denied_key = "private/denied-file.txt"

        tester.put_object(bucket_name, allowed_key, "This file is in public/ prefix")
        tester.put_object(bucket_name, denied_key, "This file is in private/ prefix")

        # Set policy allowing access to public/* only
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowPublicPrefixAccess",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/public/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Create client for secondary user
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        # Test access to allowed prefix (should succeed)
        log.info("Testing access to allowed prefix (public/*)...")
        try:
            response = secondary_client.get_object(Bucket=bucket_name, Key=allowed_key)
            log.info(f"✓ Successfully accessed object in allowed prefix")
        except ClientError as e:
            log.error(f"✗ Failed to access object in allowed prefix: {e}")
            return False

        # Test access to denied prefix (should fail)
        log.info("Testing access to denied prefix (private/*)...")
        try:
            response = secondary_client.get_object(Bucket=bucket_name, Key=denied_key)
            log.error(f"✗ Access to denied prefix succeeded (should have failed)")
            return False
        except ClientError as e:
            if e.response["Error"]["Code"] == "AccessDenied":
                log.info(f"✓ Access to denied prefix correctly blocked")
                return True
            else:
                log.error(f"✗ Unexpected error: {e}")
                return False

    except Exception as e:
        log.error(f"Prefix-based access test failed: {e}")
        return False


def test_list_bucket_policy(tester, bucket_name, secondary_user):
    """
    Test bucket policy allowing list bucket operations.

    Allow users to list objects in bucket.
    """
    log.info("=" * 80)
    log.info("TEST 7: List Bucket Access")
    log.info("=" * 80)
    log.info("Tests allowing users to list bucket contents")

    try:
        # Upload test objects
        for i in range(3):
            tester.put_object(bucket_name, f"list-test-{i}.txt", f"Test object {i}")

        # Set policy allowing list bucket
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowListBucket",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": "s3:ListBucket",
                    "Resource": f"arn:aws:s3:::{bucket_name}"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Test list operation with secondary user
        log.info(f"Testing list bucket as secondary user...")
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        try:
            response = secondary_client.list_objects_v2(Bucket=bucket_name)
            objects = response.get("Contents", [])
            log.info(f"✓ Secondary user successfully listed bucket")
            log.info(f"  Found {len(objects)} objects")
            for obj in objects[:5]:
                log.info(f"    - {obj['Key']}")
            return True
        except ClientError as e:
            log.error(f"✗ Secondary user failed to list bucket: {e}")
            return False

    except Exception as e:
        log.error(f"List bucket policy test failed: {e}")
        return False


def test_multiple_statements(tester, bucket_name, secondary_user):
    """
    Test bucket policy with multiple statements.

    Multiple statements with different permissions.
    """
    log.info("=" * 80)
    log.info("TEST 8: Multiple Policy Statements")
    log.info("=" * 80)
    log.info("Tests bucket policy with multiple statements")

    try:
        # Upload test objects
        tester.put_object(bucket_name, "data/file1.txt", "Data file 1")
        tester.put_object(bucket_name, "logs/access.log", "Log file")

        # Set policy with multiple statements
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowReadData",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/data/*"
                },
                {
                    "Sid": "AllowWriteLogs",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": "s3:PutObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/logs/*"
                },
                {
                    "Sid": "AllowListBucket",
                    "Effect": "Allow",
                    "Principal": {
                        "AWS": f"arn:aws:iam:::user/{secondary_user['user_id']}"
                    },
                    "Action": "s3:ListBucket",
                    "Resource": f"arn:aws:s3:::{bucket_name}"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Verify policy was set correctly
        retrieved_policy = tester.get_bucket_policy(bucket_name)
        if not retrieved_policy:
            log.error("Failed to retrieve bucket policy")
            return False

        statement_count = len(retrieved_policy.get("Statement", []))
        if statement_count == 3:
            log.info(f"✓ Policy has {statement_count} statements")
        else:
            log.error(f"✗ Expected 3 statements, got {statement_count}")
            return False

        # Create client for secondary user
        secondary_client = create_s3_client(
            tester.endpoint_url,
            secondary_user["access_key"],
            secondary_user["secret_key"],
            tester.region,
            False
        )

        # Test read data (should succeed)
        try:
            secondary_client.get_object(Bucket=bucket_name, Key="data/file1.txt")
            log.info(f"✓ Read access to data/* works")
        except ClientError as e:
            log.error(f"✗ Failed to read data/*: {e}")
            return False

        # Test write logs (should succeed)
        try:
            secondary_client.put_object(
                Bucket=bucket_name,
                Key="logs/new-log.txt",
                Body=b"New log entry"
            )
            log.info(f"✓ Write access to logs/* works")
        except ClientError as e:
            log.error(f"✗ Failed to write logs/*: {e}")
            return False

        # Test list bucket (should succeed)
        try:
            secondary_client.list_objects_v2(Bucket=bucket_name)
            log.info(f"✓ List bucket access works")
        except ClientError as e:
            log.error(f"✗ Failed to list bucket: {e}")
            return False

        log.info("✓ Multiple statements test passed")
        return True

    except Exception as e:
        log.error(f"Multiple statements test failed: {e}")
        return False


def test_delete_bucket_policy(tester, bucket_name):
    """
    Test deleting bucket policy.

    Remove all bucket policies.
    """
    log.info("=" * 80)
    log.info("TEST 9: Delete Bucket Policy")
    log.info("=" * 80)
    log.info("Tests removing bucket policy")

    try:
        # Set a simple policy first
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "TestPolicy",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket_name}/*"
                }
            ]
        }

        if not tester.put_bucket_policy(bucket_name, policy):
            return False

        # Verify policy exists
        retrieved_policy = tester.get_bucket_policy(bucket_name)
        if not retrieved_policy:
            log.error("Failed to verify policy was set")
            return False

        # Delete policy
        if not tester.delete_bucket_policy(bucket_name):
            return False

        # Verify policy was deleted
        retrieved_policy = tester.get_bucket_policy(bucket_name)
        if retrieved_policy is None:
            log.info("✓ Bucket policy successfully deleted")
            return True
        else:
            log.error("✗ Bucket policy still exists after deletion")
            return False

    except Exception as e:
        log.error(f"Delete bucket policy test failed: {e}")
        return False


# ============================================================================
# Main Workflow
# ============================================================================


def run_tests(args):
    """
    Run bucket policy tests.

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

        # Create primary user (bucket owner)
        if args.create_user:
            import random
            import string

            user_id = args.rgw_user or f"policy-owner-{''.join(random.choices(string.ascii_lowercase + string.digits, k=8))}"
            user = create_rgw_user_ocp(
                pod_name, namespace, user_id, "Policy Test Owner", args.rgw_zonegroup, args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )
            if not user:
                log.error("Failed to create primary user")
                return 1
            args.access_key = user["access_key"]
            args.secret_key = user["secret_key"]

            # Create secondary user for cross-user tests
            secondary_user_id = f"policy-user-{''.join(random.choices(string.ascii_lowercase + string.digits, k=8))}"
            args.secondary_user = create_rgw_user_ocp(
                pod_name,
                namespace,
                secondary_user_id,
                "Policy Test User",
                args.rgw_zonegroup,
                args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )
            if not args.secondary_user:
                log.error("Failed to create secondary user")
                return 1

        log.info("=" * 80)
        log.info("OCP Configuration:")
        log.info(f"  Namespace: {namespace}")
        log.info(f"  Endpoint: {args.endpoint_url}")
        log.info(f"  Primary User: {args.access_key}")
        if hasattr(args, 'secondary_user'):
            log.info(f"  Secondary User: {args.secondary_user['user_id']}")
        log.info("=" * 80)

    # Validate secondary user is provided
    if not hasattr(args, 'secondary_user') or not args.secondary_user:
        log.error("Secondary user is required for cross-user tests")
        log.error("Use --ocp-mode --create-user to auto-create users")
        return 1

    # Create tester
    tester = BucketPolicyTester(
        args.endpoint_url,
        args.access_key,
        args.secret_key,
        args.region,
        not args.no_verify_ssl,
    )

    # Create test bucket
    bucket_name = args.bucket_name
    log.info("")
    log.info("=" * 80)
    log.info(f"Creating test bucket: {bucket_name}")
    log.info("=" * 80)

    if not tester.create_bucket(bucket_name):
        log.error("Failed to create test bucket")
        return 1

    # Run tests
    test_results = []
    verify_ssl = not args.no_verify_ssl

    try:
        test_results.append((
            "Public Read Access",
            test_public_read_policy(tester, bucket_name, args.endpoint_url, verify_ssl)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Public Write Access",
            test_public_write_policy(tester, bucket_name, args.endpoint_url, verify_ssl)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Cross-User Put/Delete",
            test_cross_user_access(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Allow All Users Get",
            test_allow_all_users_get(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Deny Delete Operations",
            test_deny_delete_policy(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Prefix-Based Access",
            test_prefix_based_access(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "List Bucket Access",
            test_list_bucket_policy(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Multiple Statements",
            test_multiple_statements(tester, bucket_name, args.secondary_user)
        ))
        tester.delete_bucket_policy(bucket_name)

        test_results.append((
            "Delete Bucket Policy",
            test_delete_bucket_policy(tester, bucket_name)
        ))

    except Exception as e:
        log.error(f"Test execution failed: {e}")
        import traceback
        log.error(traceback.format_exc())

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
        log.info("✓ All bucket policy tests passed!")
        return 0
    else:
        log.error(f"✗ {total - passed} test(s) failed")
        return 1


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Test RGW Bucket Policies",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # OCP mode with auto-discovery and user creation
  %(prog)s --ocp-mode --create-user

  # OCP mode with specific namespace
  %(prog)s --ocp-mode --create-user \\
           --namespace openshift-storage

  # Standard mode (requires secondary user credentials)
  %(prog)s --endpoint-url http://rgw:8080 \\
           --access-key KEY1 --secret-key SECRET1 \\
           --secondary-access-key KEY2 --secondary-secret-key SECRET2
        """,
    )

    # OCP options
    parser.add_argument("--ocp-mode", action="store_true", help="Enable OCP mode")
    parser.add_argument("--create-user", action="store_true", help="Create RGW users")
    parser.add_argument("--rgw-user", help="Primary RGW user ID")
    parser.add_argument("--namespace", "-n", help="OCP namespace")
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)

    # Connection options
    parser.add_argument("--endpoint-url", "-e", help="RGW endpoint URL")
    parser.add_argument("--access-key", "-a", help="Primary user access key")
    parser.add_argument("--secret-key", "-k", help="Primary user secret key")
    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region")
    parser.add_argument("--no-verify-ssl", action="store_true", help="Disable SSL verification")

    # Secondary user (for cross-user tests)
    parser.add_argument("--secondary-access-key", help="Secondary user access key")
    parser.add_argument("--secondary-secret-key", help="Secondary user secret key")
    parser.add_argument("--secondary-user-id", help="Secondary user ID")

    # Test options
    parser.add_argument(
        "--bucket-name",
        "-b",
        default="bucket-policy-test",
        help="Test bucket name (default: bucket-policy-test)",
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Do not cleanup test resources",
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

    # Handle secondary user in standard mode
    if not args.ocp_mode:
        if not args.endpoint_url or not args.access_key or not args.secret_key:
            parser.error(
                "--endpoint-url, --access-key, and --secret-key are required "
                "(or use --ocp-mode --create-user)"
            )

        if args.secondary_access_key and args.secondary_secret_key:
            args.secondary_user = {
                "user_id": args.secondary_user_id or "secondary-user",
                "access_key": args.secondary_access_key,
                "secret_key": args.secondary_secret_key,
            }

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
