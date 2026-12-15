#!/usr/bin/env python3
"""
Script to perform RGW account and user operations using AWS CLI on OCP/ODF RGW endpoint.

This script:
1. Creates an RGW root account
2. Creates a root user on the account
3. Creates regular users
4. Creates buckets and performs object operations using AWS CLI

Designed for OpenShift/ODF environments with auto-discovery.
"""

import argparse
import json
import logging
import os
import random
import string
import subprocess
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import add_rgw_site_args, rgw_zone_flags_string

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


# ============================================================================
# OCP Helper Functions
# ============================================================================


def find_ceph_tools_pod(namespace=None):
    """
    Find ceph-tools pod in OpenShift cluster.

    Args:
        namespace (str): Specific namespace to search, or None to search all

    Returns:
        tuple: (pod_name, namespace) or (None, None) if not found
    """
    try:
        log.info("Searching for ceph-tools pod in OCP cluster...")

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

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to find ceph-tools pod: {e.stderr}")
        return None, None
    except Exception as e:
        log.error(f"Error finding ceph-tools pod: {str(e)}")
        return None, None


def get_rgw_endpoint(namespace):
    """
    Get RGW endpoint URL from OpenShift routes or services.

    Args:
        namespace (str): Namespace to search for RGW endpoint

    Returns:
        str: RGW endpoint URL or None if not found
    """
    try:
        log.info(f"Discovering RGW endpoint in namespace: {namespace}")

        # Try to find route first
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

        # If no route found, try services
        log.info("No RGW route found, checking services...")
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
                    log.warning("Using cluster-internal service IP")
                    return endpoint

        log.error("No RGW endpoint found")
        return None

    except Exception as e:
        log.error(f"Error getting RGW endpoint: {str(e)}")
        return None


# ============================================================================
# RGW Account and User Functions
# ============================================================================


def execute_radosgw_admin(pod_name, namespace, command):
    """
    Execute radosgw-admin command in OCP pod.

    Args:
        pod_name (str): Name of ceph-tools pod
        namespace (str): Namespace of the pod
        command (str): radosgw-admin command to execute

    Returns:
        dict: Parsed JSON output or None if failed
    """
    try:
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", command)
        log.info(f"{cmd}")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)

        if result.stdout.strip():
            return json.loads(result.stdout)
        return {}

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to execute radosgw-admin: {e.stderr}")
        return None
    except json.JSONDecodeError as e:
        log.error(f"Failed to parse radosgw-admin output: {e}")
        log.debug(f"Output was: {result.stdout}")
        return None
    except Exception as e:
        log.error(f"Error executing radosgw-admin: {str(e)}")
        return None


def create_rgw_account(pod_name, namespace, account_name, account_id=None, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None):
    """
    Create RGW root account.

    Args:
        pod_name (str): Name of ceph-tools pod
        namespace (str): Namespace of the pod
        account_name (str): Account name
        account_id (str): Account ID (optional, auto-generated if not provided)

    Returns:
        dict: Account details or None if failed
    """
    try:
        log.info(f"Creating RGW root account: {account_name}")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        cmd = f"radosgw-admin account create --account-name={account_name} {zone_flags}"
        if account_id:
            cmd += f" --account-id={account_id}"

        account_data = execute_radosgw_admin(pod_name, namespace, cmd)

        if account_data:
            account_id = account_data.get("id", "")
            log.info(f"Account created successfully")
            log.info(f"  Account Name: {account_name}")
            log.info(f"  Account ID: {account_id}")
            return account_data

        log.error("Failed to create account")
        return None

    except Exception as e:
        log.error(f"Error creating RGW account: {str(e)}")
        return None


def create_account_root_user(
    pod_name, namespace, account_id, user_id, display_name, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None
):
    """
    Create root user for RGW account.

    Args:
        pod_name (str): Name of ceph-tools pod
        namespace (str): Namespace of the pod
        account_id (str): Account ID
        user_id (str): User ID
        display_name (str): Display name for the user

    Returns:
        dict: User credentials with access_key and secret_key, or None if failed
    """
    try:
        log.info(f"Creating root user '{user_id}' for account {account_id}")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        cmd = (
            f"radosgw-admin user create --uid={user_id} "
            f"--display-name='{display_name}' --account-id={account_id} "
            f"--account-root {zone_flags}"
        )

        log.info(f"{cmd}")

        user_data = execute_radosgw_admin(pod_name, namespace, cmd)

        if user_data:
            keys = user_data.get("keys", [])
            if keys:
                access_key = keys[0].get("access_key")
                secret_key = keys[0].get("secret_key")
                log.info(f"Root user created successfully")
                log.info(f"  User ID: {user_id}")
                log.info(f"  Access Key: {access_key}")
                log.info(f"  Secret Key: {secret_key}")
                return {
                    "user_id": user_id,
                    "access_key": access_key,
                    "secret_key": secret_key,
                    "display_name": display_name,
                    "account_id": account_id,
                    "account_root": True,
                }

        log.error("Failed to create root user")
        return None

    except Exception as e:
        log.error(f"Error creating root user: {str(e)}")
        return None


def create_regular_user(
    pod_name, namespace, user_id, display_name, account_id=None, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None
):
    """
    Create regular RGW user.

    Args:
        pod_name (str): Name of ceph-tools pod
        namespace (str): Namespace of the pod
        user_id (str): User ID
        display_name (str): Display name for the user
        account_id (str): Account ID (optional, for account-based user)

    Returns:
        dict: User credentials or None if failed
    """
    try:
        log.info(f"Creating regular user: {user_id}")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        cmd = f"radosgw-admin user create --uid={user_id} --display-name='{display_name}' {zone_flags}"
        if account_id:
            cmd += f" --account-id={account_id}"

        user_data = execute_radosgw_admin(pod_name, namespace, cmd)

        if user_data:
            keys = user_data.get("keys", [])
            if keys:
                access_key = keys[0].get("access_key")
                secret_key = keys[0].get("secret_key")
                log.info(f"User created: {user_id}")
                log.info(f"  Access Key: {access_key}")
                return {
                    "user_id": user_id,
                    "access_key": access_key,
                    "secret_key": secret_key,
                    "display_name": display_name,
                    "account_id": account_id,
                }

        log.error(f"Failed to create user: {user_id}")
        return None

    except Exception as e:
        log.error(f"Error creating user: {str(e)}")
        return None


# ============================================================================
# AWS CLI Functions
# ============================================================================


def configure_awscli(access_key, secret_key, endpoint, profile="default", region="us-east-1"):
    """
    Configure AWS CLI with credentials.

    Args:
        access_key (str): AWS access key
        secret_key (str): AWS secret key
        endpoint (str): RGW endpoint URL
        profile (str): AWS profile name
        region (str): AWS region

    Returns:
        bool: True if successful
    """
    try:
        log.info(f"Configuring AWS CLI profile '{profile}'...")

        subprocess.run(
            ["aws", "configure", "set", "aws_access_key_id", access_key, "--profile", profile],
            check=True,
            capture_output=True,
        )

        subprocess.run(
            ["aws", "configure", "set", "aws_secret_access_key", secret_key, "--profile", profile],
            check=True,
            capture_output=True,
        )

        subprocess.run(
            ["aws", "configure", "set", "region", region, "--profile", profile],
            check=True,
            capture_output=True,
        )

        subprocess.run(
            ["aws", "configure", "set", "output", "json", "--profile", profile],
            check=True,
            capture_output=True,
        )

        log.info(f"AWS CLI configured for profile '{profile}'")
        log.info(f"Endpoint: {endpoint}")
        return True

    except Exception as e:
        log.error(f"Failed to configure AWS CLI: {str(e)}")
        return False


def create_bucket_awscli(endpoint, bucket_name, profile="default"):
    """
    Create S3 bucket using AWS CLI.

    Args:
        endpoint (str): RGW endpoint URL
        bucket_name (str): Bucket name
        profile (str): AWS CLI profile

    Returns:
        bool: True if successful
    """
    try:
        log.info(f"Creating bucket: {bucket_name}")
        cmd = ["aws", "s3", "mb", f"s3://{bucket_name}", "--endpoint-url", endpoint, "--profile", profile]
        log.info(f"{cmd}")
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        log.info(f"✓ Bucket created: {bucket_name}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to create bucket {bucket_name}: {e.stderr}")
        return False


def list_buckets_awscli(endpoint, profile="default"):
    """
    List all buckets using AWS CLI.

    Args:
        endpoint (str): RGW endpoint URL
        profile (str): AWS CLI profile

    Returns:
        list: List of bucket names
    """
    try:
        log.info("Listing buckets...")
        cmd = ["aws", "s3", "ls", "--endpoint-url", endpoint, "--profile", profile]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)

        buckets = []
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line.split()
                if len(parts) >= 3:
                    bucket_name = parts[2]
                    buckets.append(bucket_name)
                    log.info(f"  - {bucket_name}")

        log.info(f"Found {len(buckets)} buckets")
        return buckets
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to list buckets: {e.stderr}")
        return []


def put_object_awscli(endpoint, bucket_name, object_key, content, profile="default"):
    """
    Upload object to bucket using AWS CLI.

    Args:
        endpoint (str): RGW endpoint URL
        bucket_name (str): Bucket name
        object_key (str): Object key
        content (str): Object content
        profile (str): AWS CLI profile

    Returns:
        bool: True if successful
    """
    try:
        log.info(f"Uploading object: s3://{bucket_name}/{object_key}")

        # Create temporary file
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name

        cmd = [
            "aws", "s3", "cp", tmp_path, f"s3://{bucket_name}/{object_key}",
            "--endpoint-url", endpoint, "--profile", profile
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)

        os.unlink(tmp_path)
        log.info(f"✓ Object uploaded: {object_key}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to upload object {object_key}: {e.stderr}")
        return False


def get_object_awscli(endpoint, bucket_name, object_key, output_path, profile="default"):
    """
    Download object from bucket using AWS CLI.

    Args:
        endpoint (str): RGW endpoint URL
        bucket_name (str): Bucket name
        object_key (str): Object key
        output_path (str): Path to save downloaded file
        profile (str): AWS CLI profile

    Returns:
        bool: True if successful
    """
    try:
        log.info(f"Downloading object: s3://{bucket_name}/{object_key}")

        cmd = [
            "aws", "s3", "cp", f"s3://{bucket_name}/{object_key}", output_path,
            "--endpoint-url", endpoint, "--profile", profile
        ]
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)

        log.info(f"✓ Object downloaded to: {output_path}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to download object {object_key}: {e.stderr}")
        return False


def list_objects_awscli(endpoint, bucket_name, profile="default"):
    """
    List objects in bucket using AWS CLI.

    Args:
        endpoint (str): RGW endpoint URL
        bucket_name (str): Bucket name
        profile (str): AWS CLI profile

    Returns:
        list: List of object keys
    """
    try:
        log.info(f"Listing objects in bucket: {bucket_name}")
        cmd = ["aws", "s3", "ls", f"s3://{bucket_name}/", "--endpoint-url", endpoint, "--profile", profile]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)

        objects = []
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line.split()
                if len(parts) >= 4:
                    object_key = " ".join(parts[3:])
                    objects.append(object_key)
                    log.info(f"  - {object_key}")

        log.info(f"Found {len(objects)} objects in {bucket_name}")
        return objects
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to list objects: {e.stderr}")
        return []


# ============================================================================
# Utility Functions
# ============================================================================


def generate_random_string(length=8):
    """Generate random string."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


# ============================================================================
# Main Workflow
# ============================================================================


def run_workflow(args):
    """
    Run the complete RGW account operations workflow.

    Args:
        args: Parsed command-line arguments

    Returns:
        int: Exit code (0 = success)
    """
    results = {
        "accounts_created": 0,
        "root_users_created": 0,
        "regular_users_created": 0,
        "buckets_created": 0,
        "objects_uploaded": 0,
        "objects_downloaded": 0,
    }

    # Check OC CLI
    try:
        subprocess.run(oc_cmd("whoami"), capture_output=True, check=True, timeout=10)
        log.info(f"✓ Logged into OCP as: {subprocess.run(oc_cmd('whoami'), capture_output=True, text=True).stdout.strip()}")
    except (subprocess.CalledProcessError, FileNotFoundError):
        log.error("OC CLI not found or not logged in")
        log.error("Please login: oc login <server> --token <token>")
        return 1

    # Find ceph-tools pod
    pod_name, namespace = find_ceph_tools_pod(args.namespace)
    if not pod_name:
        log.error("Failed to find ceph-tools pod")
        return 1

    # Get RGW endpoint
    endpoint = args.endpoint_url or get_rgw_endpoint(namespace)
    if not endpoint:
        log.error("Failed to discover RGW endpoint")
        return 1

    log.info("=" * 80)
    log.info("STEP 1: Create RGW Root Account")
    log.info("=" * 80)

    account_name = args.account_name or f"test-account-{generate_random_string(6)}"
    account_data = create_rgw_account(
        pod_name, namespace, account_name, args.account_id, args.rgw_zonegroup, args.rgw_zone,
        rgw_realm=args.rgw_realm,
    )

    if not account_data:
        log.error("Failed to create RGW account")
        return 1

    results["accounts_created"] = 1
    account_id = account_data.get("id")

    log.info("")
    log.info("=" * 80)
    log.info("STEP 2: Create Root User on Account")
    log.info("=" * 80)

    root_user_id = args.root_user or f"rootuser{generate_random_string(6)}"
    root_user = create_account_root_user(
        pod_name,
        namespace,
        account_id,
        root_user_id,
        f"RootUser{root_user_id}",
        args.rgw_zonegroup,
        args.rgw_zone,
        rgw_realm=args.rgw_realm,
    )

    if not root_user:
        log.error("Failed to create root user")
        return 1

    results["root_users_created"] = 1

    # Configure AWS CLI with root user credentials

    log.info("")
    log.info("=" * 80)
    log.info(f"STEP 3: Create {args.num_users} Regular Users")
    log.info("=" * 80)

    users = []
    for i in range(args.num_users):
        user_id = f"{args.user_prefix}{i + 1}{generate_random_string(6)}"
        display_name = f"User{i + 1}"

        user = create_regular_user(
            pod_name, namespace, user_id, display_name, rgw_zonegroup=args.rgw_zonegroup, rgw_zone=args.rgw_zone,
            rgw_realm=args.rgw_realm,
        )
        if user:
            users.append(user)
            results["regular_users_created"] += 1
    if not configure_awscli(
        users[1]["access_key"],
        users[1]["secret_key"],
        endpoint,
    ):
        log.error("Failed to configure AWS CLI")
        return 1

    log.info(f"Created {results['regular_users_created']}/{args.num_users} regular users")

    # Save credentials if requested
    if args.save_credentials:
        all_creds = {
            "account": account_data,
            "root_user": root_user,
            "regular_users": users,
        }
        with open(args.save_credentials, "w") as f:
            json.dump(all_creds, f, indent=2)
        log.info(f"Saved credentials to: {args.save_credentials}")

    log.info("")
    log.info("=" * 80)
    log.info(f"STEP 4: Create {args.num_buckets} Buckets")
    log.info("=" * 80)

    buckets = []
    for i in range(args.num_buckets):
        bucket_name = f"{args.bucket_prefix}{i + 1}-{generate_random_string(6)}"
        if create_bucket_awscli(endpoint, bucket_name, args.profile):
            buckets.append(bucket_name)
            results["buckets_created"] += 1

    log.info(f"Created {results['buckets_created']}/{args.num_buckets} buckets")

    log.info("")
    log.info("=" * 80)
    log.info("STEP 5: List Buckets")
    log.info("=" * 80)

    listed_buckets = list_buckets_awscli(endpoint, args.profile)

    if not buckets:
        log.warning("No buckets created, skipping object operations")
        return 0

    # Use first bucket for object operations
    test_bucket = buckets[0]

    log.info("")
    log.info("=" * 80)
    log.info(f"STEP 6: Put {args.num_objects} Objects to Bucket: {test_bucket}")
    log.info("=" * 80)

    for i in range(args.num_objects):
        object_key = f"{args.object_prefix}{i + 1}.txt"
        content = (
            f"Test Object {i + 1}\n"
            f"Created: {datetime.now().isoformat()}\n"
            f"Bucket: {test_bucket}\n"
            f"Random data: {generate_random_string(100)}\n"
        )

        if put_object_awscli(endpoint, test_bucket, object_key, content, args.profile):
            results["objects_uploaded"] += 1

    log.info(f"Uploaded {results['objects_uploaded']}/{args.num_objects} objects")

    log.info("")
    log.info("=" * 80)
    log.info(f"STEP 7: List Objects in Bucket: {test_bucket}")
    log.info("=" * 80)

    objects = list_objects_awscli(endpoint, test_bucket, args.profile)

    log.info("")
    log.info("=" * 80)
    log.info(f"STEP 8: Get {args.num_objects} Objects from Bucket: {test_bucket}")
    log.info("=" * 80)

    download_dir = args.download_dir or tempfile.mkdtemp(prefix="rgw_downloads_")
    os.makedirs(download_dir, exist_ok=True)
    log.info(f"Download directory: {download_dir}")

    for i in range(min(args.num_objects, results["objects_uploaded"])):
        object_key = f"{args.object_prefix}{i + 1}.txt"
        output_path = os.path.join(download_dir, object_key)

        if get_object_awscli(endpoint, test_bucket, object_key, output_path, args.profile):
            results["objects_downloaded"] += 1

    log.info(f"Downloaded {results['objects_downloaded']} objects to {download_dir}")

    # Final Summary
    log.info("")
    log.info("=" * 80)
    log.info("WORKFLOW SUMMARY")
    log.info("=" * 80)
    log.info(f"Accounts Created:       {results['accounts_created']}")
    log.info(f"Root Users Created:     {results['root_users_created']}")
    log.info(f"Regular Users Created:  {results['regular_users_created']}")
    log.info(f"Buckets Created:        {results['buckets_created']}")
    log.info(f"Objects Uploaded:       {results['objects_uploaded']}")
    log.info(f"Objects Downloaded:     {results['objects_downloaded']}")
    log.info("=" * 80)
    log.info("✓ All operations completed successfully!")

    return 0


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="RGW Account Operations using AWS CLI on OCP/ODF",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Auto-discover everything
  %(prog)s

  # Specify namespace
  %(prog)s --namespace openshift-storage

  # Custom configuration
  %(prog)s --namespace openshift-storage \\
           --account-name my-root-account \\
           --num-users 20 \\
           --num-buckets 15 \\
           --save-credentials /tmp/rgw-creds.json
        """,
    )

    # OCP options
    parser.add_argument(
        "--namespace", "-n", help="OCP namespace (default: auto-discover)"
    )

    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)

    parser.add_argument(
        "--endpoint-url", "-e", help="RGW endpoint URL (default: auto-discover)"
    )

    # Account options
    parser.add_argument(
        "--account-name", help="RGW account name (default: auto-generate)"
    )

    parser.add_argument(
        "--account-id", help="RGW account ID (default: auto-generate)"
    )

    parser.add_argument(
        "--root-user", help="Root user ID (default: auto-generate)"
    )

    # User options
    parser.add_argument(
        "--num-users", type=int, default=10, help="Number of regular users to create (default: 10)"
    )

    parser.add_argument(
        "--user-prefix", default="testuser", help="Prefix for user IDs (default: testuser)"
    )

    # Bucket options
    parser.add_argument(
        "--num-buckets", type=int, default=10, help="Number of buckets to create (default: 10)"
    )

    parser.add_argument(
        "--bucket-prefix", default="test-bucket-", help="Prefix for bucket names (default: test-bucket-)"
    )

    # Object options
    parser.add_argument(
        "--num-objects", type=int, default=10, help="Number of objects to create (default: 10)"
    )

    parser.add_argument(
        "--object-prefix", default="test-object-", help="Prefix for object names (default: test-object-)"
    )

    parser.add_argument(
        "--download-dir", help="Directory to download objects to (default: temp directory)"
    )

    # AWS CLI options
    parser.add_argument(
        "--profile", "-p", default="default", help="AWS CLI profile (default: default)"
    )

    parser.add_argument(
        "--region", "-r", default="us-east-1", help="AWS region (default: us-east-1)"
    )

    # Other options
    parser.add_argument(
        "--save-credentials", help="Save all credentials to JSON file"
    )

    parser.add_argument(
        "--log-level",
        "-l",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Log level (default: INFO)",
    )

    args = parser.parse_args()

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    # Set log level
    log.setLevel(getattr(logging, args.log_level))

    # Run workflow
    try:
        exit_code = run_workflow(args)
        sys.exit(exit_code)
    except KeyboardInterrupt:
        log.warning("Operation interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"Unexpected error: {str(e)}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
