#!/usr/bin/env python3
"""
Script to perform RGW versioned bucket operations using boto3.

Features:
- Enable/suspend bucket versioning
- Upload multiple versions of same object
- List all versions and delete markers
- Download specific versions
- Delete specific versions
- Create and manage delete markers
- Restore previous versions
- Version lifecycle operations
- Versioned multipart uploads
- OCP/OpenShift integration with automatic pod discovery
- Automatic RGW user creation via radosgw-admin
"""

import argparse
import json
import logging
import os
import random
import string
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import add_rgw_site_args, rgw_zone_cmd_args, rgw_zone_flags_string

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


def generate_random_string(length=8):
    """Generate random string."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


def generate_test_data(size_kb=1):
    """Generate test data of specified size."""
    data = f"Version test data - {datetime.now().isoformat()}\n"
    data += "=" * 80 + "\n"
    data += generate_random_string(size_kb * 1024)
    return data.encode("utf-8")


# ============================================================================
# OCP/OpenShift Helper Functions
# ============================================================================

def find_ceph_tools_pod(namespace=None):
    """
    Find ceph-tools pod in OCP cluster.

    Args:
        namespace (str): Namespace to search (default: all namespaces)

    Returns:
        tuple: (pod_name, namespace) or (None, None)
    """
    try:
        log.info("Searching for ceph-tools pod in OCP cluster...")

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
                    log.info(f"✓ Found ceph-tools pod: {pod_name}")
                    log.info(f"  Namespace: {pod_namespace}")
                    return pod_name, pod_namespace
                else:
                    log.warning(f"Found ceph-tools pod {pod_name} but status is {pod_status}")

        log.error("No running ceph-tools pod found")
        return None, None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to search for ceph-tools pod: {e.stderr}")
        return None, None
    except FileNotFoundError:
        log.error("'oc' command not found. Please install OpenShift CLI")
        return None, None
    except Exception as e:
        log.error(f"Error searching for ceph-tools pod: {e}")
        return None, None


def get_rgw_endpoint(namespace):
    """
    Get RGW endpoint from OCP cluster.

    Args:
        namespace (str): Namespace where RGW is deployed

    Returns:
        str: RGW endpoint URL or None
    """
    try:
        log.info("Getting RGW endpoint from OCP cluster...")

        # Try to get route first
        cmd = oc_cmd("get", "route", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        routes_data = json.loads(result.stdout)

        for route in routes_data.get("items", []):
            route_name = route["metadata"]["name"]
            if "rgw" in route_name.lower():
                host = route["spec"].get("host")
                tls = route["spec"].get("tls")
                protocol = "https" if tls else "http"
                endpoint = f"{protocol}://{host}"
                log.info(f"✓ Found RGW endpoint: {endpoint}")
                return endpoint

        # If no route found, try to get service
        log.info("No route found, checking for RGW service...")
        cmd = oc_cmd("get", "svc", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        svc_data = json.loads(result.stdout)

        for svc in svc_data.get("items", []):
            svc_name = svc["metadata"]["name"]
            if "rgw" in svc_name.lower():
                cluster_ip = svc["spec"].get("clusterIP")
                ports = svc["spec"].get("ports", [])
                if cluster_ip and ports:
                    port = ports[0].get("port", 80)
                    endpoint = f"http://{cluster_ip}:{port}"
                    log.info(f"✓ Found RGW service endpoint: {endpoint}")
                    log.warning("Using cluster IP - may not be accessible from outside cluster")
                    return endpoint

        log.error("No RGW endpoint found")
        return None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to get RGW endpoint: {e.stderr}")
        return None
    except Exception as e:
        log.error(f"Error getting RGW endpoint: {e}")
        return None


def create_rgw_user_ocp(
    pod_name, namespace, user_id, display_name=None, email=None, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None
):
    """
    Create RGW user via radosgw-admin in OCP pod.

    Args:
        pod_name (str): Ceph-tools pod name
        namespace (str): Pod namespace
        user_id (str): User ID to create
        display_name (str): Display name
        email (str): User email

    Returns:
        dict: User credentials with access_key and secret_key
    """
    try:
        if not display_name:
            display_name = user_id

        log.info(f"Creating RGW user: {user_id}")

        # Build radosgw-admin command
        cmd_parts = [
            "radosgw-admin",
            "user",
            "create",
            f"--uid={user_id}",
            f"--display-name={display_name}",
        ]
        cmd_parts.extend(rgw_zone_cmd_args(rgw_zonegroup, rgw_zone, realm=rgw_realm))

        if email:
            cmd_parts.append(f"--email={email}")

        rgw_cmd = shlex.join(cmd_parts)

        # Execute in pod
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)

        # Parse output
        user_data = json.loads(result.stdout)
        keys = user_data.get("keys", [])

        if keys:
            access_key = keys[0].get("access_key")
            secret_key = keys[0].get("secret_key")

            log.info(f"✓ Created RGW user: {user_id}")
            log.info(f"  Access Key: {access_key}")
            log.debug(f"  Secret Key: {secret_key}")

            return {
                "user_id": user_id,
                "access_key": access_key,
                "secret_key": secret_key,
                "display_name": display_name
            }

        log.error("No keys found in radosgw-admin output")
        return None

    except subprocess.CalledProcessError as e:
        # User might already exist
        if "could not create user" in e.stderr.lower() or "already exists" in e.stderr.lower():
            log.warning(f"User {user_id} might already exist, attempting to get info...")
            try:
                # Try to get existing user info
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
                        "display_name": display_name
                    }
            except Exception:
                pass

        log.error(f"Failed to create RGW user: {e.stderr}")
        return None

    except subprocess.TimeoutExpired:
        log.error("Command timed out while creating RGW user")
        return None
    except Exception as e:
        log.error(f"Error creating RGW user: {e}")
        return None


class VersionedBucketOperations:
    """Class for versioned bucket operations."""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
        """
        Initialize versioned bucket operations client.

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

        self.s3_resource = boto3.resource(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
            verify=verify_ssl,
        )

        log.info(f"Initialized versioned bucket operations client")
        log.info(f"  Endpoint: {endpoint_url}")

    # ========================================================================
    # Bucket Operations
    # ========================================================================

    def create_bucket(self, bucket_name):
        """Create bucket."""
        try:
            log.info(f"Creating bucket: {bucket_name}")
            self.s3_client.create_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket created: {bucket_name}")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "BucketAlreadyOwnedByYou":
                log.info(f"Bucket already exists: {bucket_name}")
                return True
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
            log.info(f"✓ Versioning enabled on: {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to enable versioning: {e}")
            return False

    def suspend_versioning(self, bucket_name):
        """Suspend versioning on bucket."""
        try:
            log.info(f"Suspending versioning on bucket: {bucket_name}")
            self.s3_client.put_bucket_versioning(
                Bucket=bucket_name,
                VersioningConfiguration={"Status": "Suspended"}
            )
            log.info(f"✓ Versioning suspended on: {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to suspend versioning: {e}")
            return False

    def get_versioning_status(self, bucket_name):
        """Get bucket versioning status."""
        try:
            log.info(f"Getting versioning status for: {bucket_name}")
            response = self.s3_client.get_bucket_versioning(Bucket=bucket_name)
            status = response.get("Status", "Disabled")
            log.info(f"  Versioning status: {status}")
            return status
        except ClientError as e:
            log.error(f"Failed to get versioning status: {e}")
            return None

    # ========================================================================
    # Object Version Operations
    # ========================================================================

    def put_object(self, bucket_name, key, data, metadata=None):
        """
        Upload object to versioned bucket.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            data (bytes): Object data
            metadata (dict): Object metadata

        Returns:
            str: Version ID of uploaded object
        """
        try:
            log.info(f"Uploading object: s3://{bucket_name}/{key}")

            extra_args = {}
            if metadata:
                extra_args["Metadata"] = metadata

            if isinstance(data, str):
                data = data.encode("utf-8")

            response = self.s3_client.put_object(
                Bucket=bucket_name,
                Key=key,
                Body=data,
                **extra_args
            )

            version_id = response.get("VersionId", "null")
            log.info(f"✓ Object uploaded - Version ID: {version_id}")
            log.info(f"  Size: {len(data)} bytes")

            return version_id

        except ClientError as e:
            log.error(f"Failed to upload object: {e}")
            return None

    def get_object(self, bucket_name, key, version_id=None):
        """
        Download object or specific version.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            version_id (str): Specific version ID (optional)

        Returns:
            tuple: (data, version_id, metadata)
        """
        try:
            log.info(f"Downloading object: s3://{bucket_name}/{key}")
            if version_id:
                log.info(f"  Version ID: {version_id}")

            params = {"Bucket": bucket_name, "Key": key}
            if version_id:
                params["VersionId"] = version_id

            response = self.s3_client.get_object(**params)
            data = response["Body"].read()
            returned_version_id = response.get("VersionId", "null")
            metadata = response.get("Metadata", {})

            log.info(f"✓ Object downloaded - Version ID: {returned_version_id}")
            log.info(f"  Size: {len(data)} bytes")

            return data, returned_version_id, metadata

        except ClientError as e:
            log.error(f"Failed to download object: {e}")
            return None, None, None

    def list_object_versions(self, bucket_name, prefix=""):
        """
        List all versions of objects in bucket.

        Args:
            bucket_name (str): Bucket name
            prefix (str): Key prefix filter

        Returns:
            dict: Versions and delete markers
        """
        try:
            log.info(f"Listing object versions in bucket: {bucket_name}")
            if prefix:
                log.info(f"  Prefix: {prefix}")

            response = self.s3_client.list_object_versions(
                Bucket=bucket_name,
                Prefix=prefix
            )

            versions = response.get("Versions", [])
            delete_markers = response.get("DeleteMarkers", [])

            log.info(f"Found {len(versions)} versions and {len(delete_markers)} delete markers")

            # Display versions
            if versions:
                log.info("\nObject Versions:")
                for v in versions:
                    log.info(f"  Key: {v['Key']}")
                    log.info(f"    Version ID: {v['VersionId']}")
                    log.info(f"    Size: {v['Size']} bytes")
                    log.info(f"    Last Modified: {v['LastModified']}")
                    log.info(f"    Is Latest: {v['IsLatest']}")
                    log.info(f"    ETag: {v['ETag']}")
                    log.info("")

            # Display delete markers
            if delete_markers:
                log.info("\nDelete Markers:")
                for dm in delete_markers:
                    log.info(f"  Key: {dm['Key']}")
                    log.info(f"    Version ID: {dm['VersionId']}")
                    log.info(f"    Last Modified: {dm['LastModified']}")
                    log.info(f"    Is Latest: {dm['IsLatest']}")
                    log.info("")

            return {"versions": versions, "delete_markers": delete_markers}

        except ClientError as e:
            log.error(f"Failed to list object versions: {e}")
            return {"versions": [], "delete_markers": []}

    def delete_object_version(self, bucket_name, key, version_id):
        """
        Delete specific version of object.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            version_id (str): Version ID to delete

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Deleting object version: s3://{bucket_name}/{key}")
            log.info(f"  Version ID: {version_id}")

            response = self.s3_client.delete_object(
                Bucket=bucket_name,
                Key=key,
                VersionId=version_id
            )

            log.info(f"✓ Version deleted")
            if response.get("DeleteMarker"):
                log.info("  Delete marker created")

            return True

        except ClientError as e:
            log.error(f"Failed to delete object version: {e}")
            return False

    def delete_object(self, bucket_name, key):
        """
        Delete object (creates delete marker in versioned bucket).

        Args:
            bucket_name (str): Bucket name
            key (str): Object key

        Returns:
            str: Delete marker version ID
        """
        try:
            log.info(f"Deleting object (creating delete marker): s3://{bucket_name}/{key}")

            response = self.s3_client.delete_object(
                Bucket=bucket_name,
                Key=key
            )

            version_id = response.get("VersionId", "null")
            delete_marker = response.get("DeleteMarker", False)

            log.info(f"✓ Delete marker created - Version ID: {version_id}")
            log.info(f"  Is Delete Marker: {delete_marker}")

            return version_id

        except ClientError as e:
            log.error(f"Failed to delete object: {e}")
            return None

    def restore_object_version(self, bucket_name, key, version_id):
        """
        Restore previous version by copying it as the latest version.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            version_id (str): Version ID to restore

        Returns:
            str: New version ID
        """
        try:
            log.info(f"Restoring object version: s3://{bucket_name}/{key}")
            log.info(f"  From Version ID: {version_id}")

            # Copy the old version as the new current version
            copy_source = {
                "Bucket": bucket_name,
                "Key": key,
                "VersionId": version_id
            }

            response = self.s3_client.copy_object(
                CopySource=copy_source,
                Bucket=bucket_name,
                Key=key
            )

            new_version_id = response.get("VersionId", "null")
            log.info(f"✓ Object restored - New Version ID: {new_version_id}")

            return new_version_id

        except ClientError as e:
            log.error(f"Failed to restore object version: {e}")
            return None

    # ========================================================================
    # Multipart Upload with Versioning
    # ========================================================================

    def create_multipart_upload(self, bucket_name, key):
        """Create multipart upload."""
        try:
            log.info(f"Creating multipart upload: s3://{bucket_name}/{key}")
            response = self.s3_client.create_multipart_upload(
                Bucket=bucket_name,
                Key=key
            )
            upload_id = response["UploadId"]
            log.info(f"✓ Multipart upload created - Upload ID: {upload_id}")
            return upload_id
        except ClientError as e:
            log.error(f"Failed to create multipart upload: {e}")
            return None

    def upload_part(self, bucket_name, key, upload_id, part_number, data):
        """Upload part of multipart upload."""
        try:
            log.info(f"Uploading part {part_number}")
            response = self.s3_client.upload_part(
                Bucket=bucket_name,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_number,
                Body=data
            )
            etag = response["ETag"]
            log.info(f"✓ Part {part_number} uploaded - ETag: {etag}")
            return {"PartNumber": part_number, "ETag": etag}
        except ClientError as e:
            log.error(f"Failed to upload part: {e}")
            return None

    def complete_multipart_upload(self, bucket_name, key, upload_id, parts):
        """Complete multipart upload."""
        try:
            log.info(f"Completing multipart upload: {upload_id}")
            response = self.s3_client.complete_multipart_upload(
                Bucket=bucket_name,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts}
            )
            version_id = response.get("VersionId", "null")
            log.info(f"✓ Multipart upload completed - Version ID: {version_id}")
            return version_id
        except ClientError as e:
            log.error(f"Failed to complete multipart upload: {e}")
            return None

    # ========================================================================
    # Utility Functions
    # ========================================================================

    def get_latest_version_id(self, bucket_name, key):
        """Get latest version ID for object."""
        try:
            response = self.s3_client.list_object_versions(
                Bucket=bucket_name,
                Prefix=key,
                MaxKeys=1
            )
            versions = response.get("Versions", [])
            if versions and versions[0]["Key"] == key:
                return versions[0]["VersionId"]
            return None
        except ClientError as e:
            log.error(f"Failed to get latest version: {e}")
            return None

    def delete_all_versions(self, bucket_name, key):
        """Delete all versions of an object."""
        try:
            log.info(f"Deleting all versions of: s3://{bucket_name}/{key}")

            response = self.s3_client.list_object_versions(
                Bucket=bucket_name,
                Prefix=key
            )

            versions = response.get("Versions", [])
            delete_markers = response.get("DeleteMarkers", [])

            deleted_count = 0

            # Delete all versions
            for version in versions:
                if version["Key"] == key:
                    self.delete_object_version(bucket_name, key, version["VersionId"])
                    deleted_count += 1

            # Delete all delete markers
            for dm in delete_markers:
                if dm["Key"] == key:
                    self.delete_object_version(bucket_name, key, dm["VersionId"])
                    deleted_count += 1

            log.info(f"✓ Deleted {deleted_count} versions and delete markers")
            return deleted_count

        except ClientError as e:
            log.error(f"Failed to delete all versions: {e}")
            return 0

    def delete_bucket(self, bucket_name, force=False):
        """Delete bucket."""
        try:
            log.info(f"Deleting bucket: {bucket_name}")

            if force:
                log.info("  Force deleting - removing all objects and versions...")

                # List and delete all versions
                response = self.s3_client.list_object_versions(Bucket=bucket_name)

                versions = response.get("Versions", [])
                delete_markers = response.get("DeleteMarkers", [])

                # Delete all versions
                for version in versions:
                    self.s3_client.delete_object(
                        Bucket=bucket_name,
                        Key=version["Key"],
                        VersionId=version["VersionId"]
                    )

                # Delete all delete markers
                for dm in delete_markers:
                    self.s3_client.delete_object(
                        Bucket=bucket_name,
                        Key=dm["Key"],
                        VersionId=dm["VersionId"]
                    )

                log.info(f"  Deleted {len(versions)} versions and {len(delete_markers)} delete markers")

            self.s3_client.delete_bucket(Bucket=bucket_name)
            log.info(f"✓ Bucket deleted: {bucket_name}")
            return True

        except ClientError as e:
            log.error(f"Failed to delete bucket: {e}")
            return False


def run_versioning_workflow(args):
    """
    Run versioned bucket operations workflow.

    Args:
        args: Command-line arguments

    Returns:
        bool: True if successful
    """
    log.info("=" * 80)
    log.info("RGW VERSIONED BUCKET OPERATIONS")
    if args.ocp_mode:
        log.info("(OCP/OpenShift Mode)")
    log.info("=" * 80)

    try:
        # OCP Mode: Setup
        if args.ocp_mode:
            log.info("\n" + "=" * 80)
            log.info("OCP SETUP: Discovering RGW Infrastructure")
            log.info("=" * 80)

            # Find ceph-tools pod
            pod_name, pod_namespace = find_ceph_tools_pod(args.namespace)
            if not pod_name:
                log.error("Failed to find ceph-tools pod")
                log.error("Please ensure ceph-tools pod is running in the cluster")
                return False

            # Get RGW endpoint
            endpoint_url = args.endpoint_url
            if not endpoint_url:
                endpoint_url = get_rgw_endpoint(pod_namespace)
                if not endpoint_url:
                    log.error("Failed to discover RGW endpoint")
                    log.error("Please provide endpoint URL explicitly with --endpoint-url")
                    return False

            # Create RGW user if needed
            access_key = args.access_key
            secret_key = args.secret_key

            if args.create_user or (not access_key or not secret_key):
                user_id = args.rgw_user or f"versioningtestuser{generate_random_string(6)}"
                log.info(f"\nCreating RGW user: {user_id}")

                user_creds = create_rgw_user_ocp(
                    pod_name,
                    pod_namespace,
                    user_id,
                    f"VersioningTestUser{user_id}",
                    f"{user_id}@example.com",
                    args.rgw_zonegroup,
                    args.rgw_zone,
                    rgw_realm=args.rgw_realm,
                )

                if not user_creds:
                    log.error("Failed to create RGW user")
                    return False

                access_key = user_creds["access_key"]
                secret_key = user_creds["secret_key"]

            log.info("\n✓ OCP Setup Complete")
            log.info(f"  Endpoint: {endpoint_url}")
            log.info(f"  Access Key: {access_key}")

        else:
            # Standard Mode: Use provided credentials
            endpoint_url = args.endpoint_url
            access_key = args.access_key
            secret_key = args.secret_key

        # Initialize client
        ops = VersionedBucketOperations(
            endpoint_url,
            access_key,
            secret_key,
            args.region,
            not args.no_verify_ssl
        )

        bucket_name = args.bucket_name
        test_key = "test-versioned-object.txt"

        # Workflow Step 1: Create bucket and enable versioning
        log.info("\n" + "=" * 80)
        log.info("STEP 1: Create Bucket and Enable Versioning")
        log.info("=" * 80)

        ops.create_bucket(bucket_name)
        ops.enable_versioning(bucket_name)
        status = ops.get_versioning_status(bucket_name)

        if status != "Enabled":
            log.error("Failed to enable versioning")
            return False

        # Workflow Step 2: Upload multiple versions
        log.info("\n" + "=" * 80)
        log.info("STEP 2: Upload Multiple Versions of Same Object")
        log.info("=" * 80)

        version_ids = []
        for i in range(args.version_count):
            data = f"Version {i + 1} - {datetime.now().isoformat()}\n"
            data += f"Content: {generate_random_string(100)}\n"

            version_id = ops.put_object(
                bucket_name,
                test_key,
                data.encode(),
                metadata={"version": str(i + 1)}
            )
            if version_id:
                version_ids.append(version_id)
            time.sleep(0.5)  # Small delay between versions

        log.info(f"\n✓ Created {len(version_ids)} versions")

        # Workflow Step 3: List all versions
        log.info("\n" + "=" * 80)
        log.info("STEP 3: List All Object Versions")
        log.info("=" * 80)

        result = ops.list_object_versions(bucket_name, test_key)
        versions = result["versions"]

        # Workflow Step 4: Download specific versions
        log.info("\n" + "=" * 80)
        log.info("STEP 4: Download Specific Versions")
        log.info("=" * 80)

        if len(version_ids) >= 2:
            # Download first version
            log.info(f"\nDownloading first version: {version_ids[0]}")
            data1, vid1, meta1 = ops.get_object(bucket_name, test_key, version_ids[0])
            if data1:
                log.info(f"  Content preview: {data1[:100].decode()}")

            # Download latest version
            log.info(f"\nDownloading latest version: {version_ids[-1]}")
            data2, vid2, meta2 = ops.get_object(bucket_name, test_key, version_ids[-1])
            if data2:
                log.info(f"  Content preview: {data2[:100].decode()}")

        # Workflow Step 5: Create delete marker
        log.info("\n" + "=" * 80)
        log.info("STEP 5: Create Delete Marker")
        log.info("=" * 80)

        delete_marker_id = ops.delete_object(bucket_name, test_key)
        log.info(f"\nDelete marker created: {delete_marker_id}")

        # List versions again to show delete marker
        log.info("\nListing versions after delete:")
        ops.list_object_versions(bucket_name, test_key)

        # Workflow Step 6: Restore previous version
        log.info("\n" + "=" * 80)
        log.info("STEP 6: Restore Previous Version")
        log.info("=" * 80)

        if len(version_ids) >= 1:
            log.info(f"Restoring version: {version_ids[-1]}")
            new_version_id = ops.restore_object_version(bucket_name, test_key, version_ids[-1])

            # Verify restoration
            data, vid, meta = ops.get_object(bucket_name, test_key)
            if data:
                log.info(f"\nRestored object content preview:")
                log.info(f"  {data[:150].decode()}")

        # Workflow Step 7: Delete specific version
        log.info("\n" + "=" * 80)
        log.info("STEP 7: Delete Specific Version")
        log.info("=" * 80)

        if len(version_ids) >= 2:
            log.info(f"Deleting version: {version_ids[0]}")
            ops.delete_object_version(bucket_name, test_key, version_ids[0])

            log.info("\nListing versions after specific version delete:")
            ops.list_object_versions(bucket_name, test_key)

        # Workflow Step 8: Suspend versioning
        log.info("\n" + "=" * 80)
        log.info("STEP 8: Suspend Versioning")
        log.info("=" * 80)

        ops.suspend_versioning(bucket_name)
        status = ops.get_versioning_status(bucket_name)
        log.info(f"Versioning status after suspend: {status}")

        # Upload object with versioning suspended
        log.info("\nUploading object with versioning suspended:")
        version_id = ops.put_object(
            bucket_name,
            "suspended-version-object.txt",
            b"Data uploaded with versioning suspended"
        )
        log.info(f"Version ID (should be 'null'): {version_id}")

        # Workflow Step 9: Multipart upload with versioning
        log.info("\n" + "=" * 80)
        log.info("STEP 9: Multipart Upload with Versioning")
        log.info("=" * 80)

        # Re-enable versioning
        ops.enable_versioning(bucket_name)

        multipart_key = "multipart-versioned-object.bin"
        upload_id = ops.create_multipart_upload(bucket_name, multipart_key)

        if upload_id:
            parts = []
            part_size = 5 * 1024 * 1024  # 5 MB parts

            for part_num in range(1, 3):  # Upload 2 parts
                data = generate_test_data(part_size // 1024)
                part = ops.upload_part(bucket_name, multipart_key, upload_id, part_num, data)
                if part:
                    parts.append(part)

            if len(parts) == 2:
                version_id = ops.complete_multipart_upload(bucket_name, multipart_key, upload_id, parts)
                log.info(f"Multipart upload version ID: {version_id}")

        # Workflow Step 10: Summary
        log.info("\n" + "=" * 80)
        log.info("STEP 10: Final Summary")
        log.info("=" * 80)

        log.info(f"\nFinal bucket contents:")
        final_result = ops.list_object_versions(bucket_name)
        log.info(f"\nTotal versions: {len(final_result['versions'])}")
        log.info(f"Total delete markers: {len(final_result['delete_markers'])}")

        # Cleanup
        if args.cleanup:
            log.info("\n" + "=" * 80)
            log.info("CLEANUP: Deleting Bucket and All Versions")
            log.info("=" * 80)
            ops.delete_bucket(bucket_name, force=True)

        log.info("\n" + "=" * 80)
        log.info("✓ Versioned bucket operations completed successfully!")
        log.info("=" * 80)

        return True

    except Exception as e:
        log.error(f"Workflow failed: {e}", exc_info=True)
        return False


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Perform RGW versioned bucket operations (supports OCP/OpenShift mode)"
    )

    # Connection parameters
    parser.add_argument(
        "--endpoint-url", "-e",
        help="RGW endpoint URL (auto-discovered in OCP mode if not provided)"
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

    # OCP/OpenShift parameters
    parser.add_argument(
        "--ocp-mode",
        action="store_true",
        help="Enable OCP/OpenShift mode (auto-discover pod, endpoint, create user)"
    )
    parser.add_argument(
        "--namespace", "-n",
        help="OCP namespace to search for ceph-tools pod (default: search all namespaces)"
    )
    parser.add_argument(
        "--pod-name",
        help="Specific ceph-tools pod name (auto-discovered if not provided)"
    )
    parser.add_argument(
        "--create-user",
        action="store_true",
        help="Create RGW user via radosgw-admin (requires OCP mode or direct pod access)"
    )
    parser.add_argument(
        "--rgw-user",
        help="RGW user ID to create (auto-generated if not provided)"
    )
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)

    # Test parameters
    parser.add_argument(
        "--bucket-name", "-b",
        default="versioned-test-bucket",
        help="Bucket name (default: versioned-test-bucket)"
    )
    parser.add_argument(
        "--version-count",
        type=int,
        default=5,
        help="Number of versions to create (default: 5)"
    )
    parser.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="Clean up resources after demo (default: True)"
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
        help="Set log level (default: INFO)"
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
        # Standard mode requires credentials
        if not args.endpoint_url:
            parser.error("--endpoint-url is required in standard mode (use --ocp-mode for auto-discovery)")
        if not args.access_key or not args.secret_key:
            parser.error("--access-key and --secret-key are required in standard mode")

    # Run workflow
    try:
        success = run_versioning_workflow(args)
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        log.warning("\nWorkflow interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"\nUnexpected error: {str(e)}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
