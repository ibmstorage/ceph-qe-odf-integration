#!/usr/bin/env python3
"""
Script to perform RGW operations using AWS CLI and boto3.
Creates accounts, users, buckets, and performs object operations.

Supports both standalone RGW and OpenShift/ODF RGW endpoints.
"""

import argparse
import json
import logging
import os
import random
import string
import subprocess
import shlex
import sys
import tempfile
from datetime import datetime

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
    print("Warning: boto3 not available. Install with: pip3 install boto3")

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


# ============================================================================
# OCP/ODF Helper Functions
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
            # Search in specific namespace
            cmd = oc_cmd("get", "pods", "-n", namespace, "-o", "json")
        else:
            # Search all namespaces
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

        # Try to find route first (preferred for external access)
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

        # If no route found, try to find service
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
                    log.warning("Using cluster-internal service IP - may not be accessible externally")
                    return endpoint

        log.error("No RGW endpoint found in routes or services")
        return None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to get RGW endpoint: {e.stderr}")
        return None
    except Exception as e:
        log.error(f"Error getting RGW endpoint: {str(e)}")
        return None


def create_rgw_user_ocp(pod_name, namespace, user_id, display_name, rgw_zonegroup, rgw_zone, rgw_realm=None):
    """
    Create RGW user via radosgw-admin in OCP pod.

    Args:
        pod_name (str): Name of ceph-tools pod
        namespace (str): Namespace of the pod
        user_id (str): User ID to create
        display_name (str): Display name for the user

    Returns:
        dict: User credentials with access_key and secret_key, or None if failed
    """
    try:
        log.info(f"Creating RGW user '{user_id}' via OCP pod {pod_name}...")

        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        rgw_cmd = (
            f"radosgw-admin user create --uid={user_id} --display-name='{display_name}' "
            f"{zone_flags}"
        )
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        user_data = json.loads(result.stdout)

        keys = user_data.get("keys", [])
        if keys:
            access_key = keys[0].get("access_key")
            secret_key = keys[0].get("secret_key")
            log.info(f"User created successfully")
            log.info(f"  User ID: {user_id}")
            log.info(f"  Access Key: {access_key}")
            log.info(f"  Secret Key: {secret_key}")
            return {
                "user_id": user_id,
                "access_key": access_key,
                "secret_key": secret_key,
                "display_name": display_name,
            }

        log.error("No keys found in user creation response")
        return None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to create RGW user: {e.stderr}")
        return None
    except json.JSONDecodeError as e:
        log.error(f"Failed to parse radosgw-admin output: {e}")
        return None
    except Exception as e:
        log.error(f"Error creating RGW user: {str(e)}")
        return None


# ============================================================================
# Core RGW Functions
# ============================================================================


def generate_random_string(length=8):
    """Generate a random string of specified length."""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


def create_rgw_user_radosgw_admin(
    uid, display_name, pod_name=None, namespace=None, email=None, access_key=None, secret_key=None, rgw_zonegroup=None, rgw_zone=None, rgw_realm=None
):
    """
    Create RGW user using radosgw-admin command.

    Args:
        uid (str): User ID
        display_name (str): Display name for the user
        pod_name (str): Name of ceph-tools pod (if running via OCP)
        namespace (str): Namespace of the pod
        email (str): Email for the user
        access_key (str): Specific access key (optional)
        secret_key (str): Specific secret key (optional)

    Returns:
        dict: User credentials with access_key and secret_key
    """
    try:
        log.info(f"Creating RGW user: {uid}")

        cmd_parts = ["radosgw-admin", "user", "create", f"--uid={uid}", f"--display-name={display_name}"]

        cmd_parts.extend(shlex.split(rgw_zone_flags_string(rgw_zonegroup, rgw_zone, rgw_realm)))

        if email:
            cmd_parts.append(f"--email={email}")
        if access_key:
            cmd_parts.append(f"--access-key={access_key}")
        if secret_key:
            cmd_parts.append(f"--secret-key={secret_key}")

        if pod_name and namespace:
            # Running via OCP pod
            rgw_cmd = shlex.join(cmd_parts)
            cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)
            result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        else:
            # Running directly
            result = subprocess.run(cmd_parts, capture_output=True, text=True, check=True, timeout=60)

        user_data = json.loads(result.stdout)
        keys = user_data.get("keys", [])

        if keys:
            return {
                "user_id": uid,
                "access_key": keys[0].get("access_key"),
                "secret_key": keys[0].get("secret_key"),
                "display_name": display_name,
            }

        return None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to create user {uid}: {e.stderr}")
        return None
    except Exception as e:
        log.error(f"Error creating user {uid}: {str(e)}")
        return None


def configure_awscli(access_key, secret_key, endpoint=None, profile="default", region="us-east-1"):
    """
    Configure AWS CLI with the provided credentials.

    Args:
        access_key (str): AWS/RGW access key
        secret_key (str): AWS/RGW secret key
        endpoint (str): Optional endpoint URL for RGW
        profile (str): AWS profile name (default: 'default')
        region (str): AWS region (default: 'us-east-1')

    Returns:
        bool: True if configuration successful, False otherwise
    """
    try:
        log.info(f"Configuring AWS CLI with profile '{profile}'...")

        # Configure access key
        subprocess.run(
            ["aws", "configure", "set", "aws_access_key_id", access_key, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure secret key
        subprocess.run(
            ["aws", "configure", "set", "aws_secret_access_key", secret_key, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure region
        subprocess.run(
            ["aws", "configure", "set", "region", region, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure output format
        subprocess.run(
            ["aws", "configure", "set", "output", "json", "--profile", profile],
            check=True,
            capture_output=True
        )

        # If endpoint is provided, configure it
        if endpoint:
            # Create/update config file to include endpoint
            home_dir = os.path.expanduser("~")
            config_file = os.path.join(home_dir, ".aws", "config")

            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            # Note: aws configure doesn't support setting endpoint directly
            # Users will need to use --endpoint-url flag or set it in config manually
            log.info(f"RGW Endpoint: {endpoint}")
            log.info(f"Use '--endpoint-url {endpoint}' flag with AWS CLI commands")

        log.info(f"AWS CLI configured successfully with profile '{profile}'")
        log.info(f"Access Key: {access_key}")
        log.info(f"Test with: aws s3 ls --profile {profile}" + (f" --endpoint-url {endpoint}" if endpoint else ""))

        return True

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to configure AWS CLI: {e}")
        return False
    except Exception as e:
        log.error(f"Unexpected error while configuring AWS CLI: {str(e)}")
        return False


def create_s3_client(endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
    """
    Create boto3 S3 client.

    Args:
        endpoint_url (str): RGW endpoint URL
        access_key (str): Access key
        secret_key (str): Secret key
        region (str): AWS region
        verify_ssl (bool): Whether to verify SSL certificates

    Returns:
        boto3.client: S3 client object
    """
    if not BOTO3_AVAILABLE:
        log.error("boto3 is not available")
        return None

    try:
        s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
            verify=verify_ssl,
        )
        log.debug(f"Created S3 client for endpoint: {endpoint_url}")
        return s3_client
    except Exception as e:
        log.error(f"Failed to create S3 client: {str(e)}")
        return None


def create_bucket_boto3(s3_client, bucket_name):
    """
    Create S3 bucket using boto3.

    Args:
        s3_client: boto3 S3 client
        bucket_name (str): Name of the bucket

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        log.info(f"Creating bucket: {bucket_name}")
        s3_client.create_bucket(Bucket=bucket_name)
        log.info(f"Successfully created bucket: {bucket_name}")
        return True
    except ClientError as e:
        log.error(f"Failed to create bucket {bucket_name}: {e}")
        return False
    except Exception as e:
        log.error(f"Error creating bucket {bucket_name}: {str(e)}")
        return False


def create_bucket_awscli(endpoint_url, bucket_name, profile="default"):
    """
    Create S3 bucket using AWS CLI.

    Args:
        endpoint_url (str): RGW endpoint URL
        bucket_name (str): Name of the bucket
        profile (str): AWS CLI profile to use

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        log.info(f"Creating bucket: {bucket_name}")
        cmd = ["aws", "s3", "mb", f"s3://{bucket_name}", "--endpoint-url", endpoint_url, "--profile", profile]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        log.info(f"Successfully created bucket: {bucket_name}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to create bucket {bucket_name}: {e.stderr}")
        return False
    except Exception as e:
        log.error(f"Error creating bucket {bucket_name}: {str(e)}")
        return False


def list_buckets_boto3(s3_client):
    """
    List all buckets using boto3.

    Args:
        s3_client: boto3 S3 client

    Returns:
        list: List of bucket names
    """
    try:
        log.info("Listing buckets...")
        response = s3_client.list_buckets()
        buckets = [bucket["Name"] for bucket in response.get("Buckets", [])]
        log.info(f"Found {len(buckets)} buckets:")
        for bucket in buckets:
            log.info(f"  - {bucket}")
        return buckets
    except ClientError as e:
        log.error(f"Failed to list buckets: {e}")
        return []
    except Exception as e:
        log.error(f"Error listing buckets: {str(e)}")
        return []


def list_buckets_awscli(endpoint_url, profile="default"):
    """
    List all buckets using AWS CLI.

    Args:
        endpoint_url (str): RGW endpoint URL
        profile (str): AWS CLI profile to use

    Returns:
        list: List of bucket names
    """
    try:
        log.info("Listing buckets...")
        cmd = ["aws", "s3", "ls", "--endpoint-url", endpoint_url, "--profile", profile]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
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
    except Exception as e:
        log.error(f"Error listing buckets: {str(e)}")
        return []


def put_object_boto3(s3_client, bucket_name, object_key, data):
    """
    Upload object to bucket using boto3.

    Args:
        s3_client: boto3 S3 client
        bucket_name (str): Bucket name
        object_key (str): Object key/name
        data (bytes or str): Object data

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        log.info(f"Uploading object: s3://{bucket_name}/{object_key}")
        if isinstance(data, str):
            data = data.encode("utf-8")
        s3_client.put_object(Bucket=bucket_name, Key=object_key, Body=data)
        log.info(f"Successfully uploaded object: {object_key}")
        return True
    except ClientError as e:
        log.error(f"Failed to upload object {object_key}: {e}")
        return False
    except Exception as e:
        log.error(f"Error uploading object {object_key}: {str(e)}")
        return False


def put_object_awscli(endpoint_url, bucket_name, object_key, file_path, profile="default"):
    """
    Upload object to bucket using AWS CLI.

    Args:
        endpoint_url (str): RGW endpoint URL
        bucket_name (str): Bucket name
        object_key (str): Object key/name
        file_path (str): Path to file to upload
        profile (str): AWS CLI profile to use

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        log.info(f"Uploading object: s3://{bucket_name}/{object_key}")
        cmd = [
            "aws",
            "s3",
            "cp",
            file_path,
            f"s3://{bucket_name}/{object_key}",
            "--endpoint-url",
            endpoint_url,
            "--profile",
            profile,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        log.info(f"Successfully uploaded object: {object_key}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to upload object {object_key}: {e.stderr}")
        return False
    except Exception as e:
        log.error(f"Error uploading object {object_key}: {str(e)}")
        return False


def get_object_boto3(s3_client, bucket_name, object_key):
    """
    Download object from bucket using boto3.

    Args:
        s3_client: boto3 S3 client
        bucket_name (str): Bucket name
        object_key (str): Object key/name

    Returns:
        bytes: Object data, or None if failed
    """
    try:
        log.info(f"Downloading object: s3://{bucket_name}/{object_key}")
        response = s3_client.get_object(Bucket=bucket_name, Key=object_key)
        data = response["Body"].read()
        log.info(f"Successfully downloaded object: {object_key} ({len(data)} bytes)")
        return data
    except ClientError as e:
        log.error(f"Failed to download object {object_key}: {e}")
        return None
    except Exception as e:
        log.error(f"Error downloading object {object_key}: {str(e)}")
        return None


def get_object_awscli(endpoint_url, bucket_name, object_key, output_path, profile="default"):
    """
    Download object from bucket using AWS CLI.

    Args:
        endpoint_url (str): RGW endpoint URL
        bucket_name (str): Bucket name
        object_key (str): Object key/name
        output_path (str): Path to save the downloaded file
        profile (str): AWS CLI profile to use

    Returns:
        bool: True if successful, False otherwise
    """
    try:
        log.info(f"Downloading object: s3://{bucket_name}/{object_key}")
        cmd = [
            "aws",
            "s3",
            "cp",
            f"s3://{bucket_name}/{object_key}",
            output_path,
            "--endpoint-url",
            endpoint_url,
            "--profile",
            profile,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        log.info(f"Successfully downloaded object: {object_key} to {output_path}")
        return True
    except subprocess.CalledProcessError as e:
        log.error(f"Failed to download object {object_key}: {e.stderr}")
        return False
    except Exception as e:
        log.error(f"Error downloading object {object_key}: {str(e)}")
        return False


def list_objects_boto3(s3_client, bucket_name):
    """
    List objects in bucket using boto3.

    Args:
        s3_client: boto3 S3 client
        bucket_name (str): Bucket name

    Returns:
        list: List of object keys
    """
    try:
        log.info(f"Listing objects in bucket: {bucket_name}")
        response = s3_client.list_objects_v2(Bucket=bucket_name)
        objects = [obj["Key"] for obj in response.get("Contents", [])]
        log.info(f"Found {len(objects)} objects in {bucket_name}:")
        for obj in objects:
            log.info(f"  - {obj}")
        return objects
    except ClientError as e:
        log.error(f"Failed to list objects in {bucket_name}: {e}")
        return []
    except Exception as e:
        log.error(f"Error listing objects in {bucket_name}: {str(e)}")
        return []


def list_objects_awscli(endpoint_url, bucket_name, profile="default"):
    """
    List objects in bucket using AWS CLI.

    Args:
        endpoint_url (str): RGW endpoint URL
        bucket_name (str): Bucket name
        profile (str): AWS CLI profile to use

    Returns:
        list: List of object keys
    """
    try:
        log.info(f"Listing objects in bucket: {bucket_name}")
        cmd = ["aws", "s3", "ls", f"s3://{bucket_name}/", "--endpoint-url", endpoint_url, "--profile", profile]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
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
        log.error(f"Failed to list objects in {bucket_name}: {e.stderr}")
        return []
    except Exception as e:
        log.error(f"Error listing objects in {bucket_name}: {str(e)}")
        return []


def run_workflow(args):
    """
    Run the complete RGW operations workflow.

    Args:
        args: Parsed command-line arguments

    Returns:
        bool: True if all operations successful, False otherwise
    """
    results = {"users_created": 0, "buckets_created": 0, "objects_uploaded": 0, "objects_downloaded": 0}

    # OCP Mode: Auto-discover endpoint and create user if needed
    if args.ocp_mode:
        log.info("=" * 80)
        log.info("OCP Mode: Auto-discovering RGW endpoint")
        log.info("=" * 80)

        # Check if oc is available
        try:
            subprocess.run(
                oc_cmd("whoami"), capture_output=True, check=True, timeout=10
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            log.error("OC CLI not found or not logged in")
            log.error("Please install OC CLI and login to your cluster:")
            log.error("  oc login <server> --token <token>")
            return False

        # Find ceph-tools pod
        pod_name, namespace = find_ceph_tools_pod(args.namespace)
        if not pod_name:
            log.error("Failed to find ceph-tools pod. Ensure you're logged into OCP cluster.")
            log.error("Run: oc login <server> --token <token>")
            return False

        args.pod_name = pod_name
        args.namespace = namespace

        # Get RGW endpoint
        if not args.endpoint_url:
            endpoint = get_rgw_endpoint(namespace)
            if not endpoint:
                log.error("Failed to discover RGW endpoint")
                return False
            args.endpoint_url = endpoint

        # Create user if requested
        if args.create_user:
            user_id = args.rgw_user or f"test-user-{generate_random_string(8)}"
            display_name = f"Test User {user_id}"

            user_creds = create_rgw_user_ocp(
                pod_name, namespace, user_id, display_name, args.rgw_zonegroup, args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )
            if not user_creds:
                log.error("Failed to create RGW user")
                return False

            args.access_key = user_creds["access_key"]
            args.secret_key = user_creds["secret_key"]
            args.rgw_user = user_id

        log.info("=" * 80)
        log.info("OCP Configuration:")
        log.info(f"  Namespace: {namespace}")
        log.info(f"  Pod: {pod_name}")
        log.info(f"  Endpoint: {args.endpoint_url}")
        if args.create_user:
            log.info(f"  User: {args.rgw_user}")
            log.info(f"  Access Key: {args.access_key}")
        log.info("=" * 80)

    # Create S3 client if using boto3
    s3_client = None
    if args.use_boto3:
        if not BOTO3_AVAILABLE:
            log.error("boto3 is required for --use-boto3 option")
            return False

        if not args.access_key or not args.secret_key:
            log.error("--access-key and --secret-key are required for boto3")
            return False

        s3_client = create_s3_client(
            args.endpoint_url, args.access_key, args.secret_key, args.region, not args.no_verify_ssl
        )
        if not s3_client:
            return False

    # Configure AWS CLI if we have credentials and not using boto3
    if args.access_key and args.secret_key and not args.use_boto3:
        log.info("Configuring AWS CLI...")
        configure_awscli(
            args.access_key,
            args.secret_key,
            args.endpoint_url,
            args.profile,
            args.region,
        )

    # Step 1: Create regular users
    if args.create_users > 0:
        log.info(f"Creating {args.create_users} RGW users...")
        users = []
        for i in range(args.create_users):
            user_id = f"{args.user_prefix}{i + 1}{generate_random_string(6)}"
            display_name = f"User {i + 1}"
            email = f"{user_id}@example.com" if args.include_email else None

            user_creds = create_rgw_user_ocp(
                args.pod_name,
                args.namespace,
                user_id,
                display_name,
                args.rgw_zonegroup,
                args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )

            if user_creds:
                users.append(user_creds)
                results["users_created"] += 1
            else:
                log.warning(f"Failed to create user: {user_id}")

        log.info(f"Created {results['users_created']} users successfully")
        if not users:
            log.error("No users were created; cannot continue bucket/object operations")
            return False

        configure_awscli(
            users[0]["access_key"],
            users[0]["secret_key"],
            args.endpoint_url,
            args.profile,
            args.region,
        )

        # Save user credentials
        if users and args.save_credentials:
            creds_file = args.save_credentials
            with open(creds_file, "w") as f:
                json.dump(users, f, indent=2)
            log.info(f"Saved user credentials to: {creds_file}")

    # Step 2: Create buckets
    if args.create_buckets > 0:
        log.info(f"Creating {args.create_buckets} buckets...")
        buckets = []
        for i in range(args.create_buckets):
            bucket_name = f"{args.bucket_prefix}{i + 1}-{generate_random_string(6)}"

            if args.use_boto3:
                success = create_bucket_boto3(s3_client, bucket_name)
            else:
                success = create_bucket_awscli(args.endpoint_url, bucket_name, args.profile)

            if success:
                buckets.append(bucket_name)
                results["buckets_created"] += 1
            else:
                log.warning(f"Failed to create bucket: {bucket_name}")

        log.info(f"Created {results['buckets_created']} buckets successfully")

    # Step 3: List buckets
    if args.list_buckets:
        log.info("Listing all buckets...")
        if args.use_boto3:
            buckets = list_buckets_boto3(s3_client)
        else:
            buckets = list_buckets_awscli(args.endpoint_url, args.profile)

        if not buckets:
            log.warning("No buckets found")
            if args.create_buckets == 0:
                log.info("Skipping object operations as no buckets exist")
                return True

    # Step 4: Upload objects
    if args.upload_objects > 0 and results["buckets_created"] > 0:
        log.info(f"Uploading {args.upload_objects} objects to each bucket...")
        bucket_name = buckets[0] if "buckets" in locals() and buckets else f"{args.bucket_prefix}1"

        for i in range(args.upload_objects):
            object_key = f"{args.object_prefix}{i + 1}.txt"
            object_data = f"Test object {i + 1} created at {datetime.now().isoformat()}\n"
            object_data += "=" * 80 + "\n"
            object_data += f"This is test data for object {object_key}\n"
            object_data += f"Random data: {generate_random_string(100)}\n"

            if args.use_boto3:
                success = put_object_boto3(s3_client, bucket_name, object_key, object_data)
            else:
                # Create temporary file for AWS CLI
                with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as tmp_file:
                    tmp_file.write(object_data)
                    tmp_path = tmp_file.name

                success = put_object_awscli(args.endpoint_url, bucket_name, object_key, tmp_path, args.profile)
                os.unlink(tmp_path)

            if success:
                results["objects_uploaded"] += 1
            else:
                log.warning(f"Failed to upload object: {object_key}")

        log.info(f"Uploaded {results['objects_uploaded']} objects successfully")

    # Step 5: List objects in bucket
    if args.list_objects and results["buckets_created"] > 0:
        bucket_name = buckets[0] if "buckets" in locals() and buckets else f"{args.bucket_prefix}1"
        log.info(f"Listing objects in bucket: {bucket_name}")

        if args.use_boto3:
            list_objects_boto3(s3_client, bucket_name)
        else:
            list_objects_awscli(args.endpoint_url, bucket_name, args.profile)

    # Step 6: Download objects
    if args.download_objects > 0 and results["objects_uploaded"] > 0:
        log.info(f"Downloading {args.download_objects} objects...")
        bucket_name = buckets[0] if "buckets" in locals() and buckets else f"{args.bucket_prefix}1"

        download_dir = args.download_dir or tempfile.mkdtemp(prefix="rgw_downloads_")
        os.makedirs(download_dir, exist_ok=True)
        log.info(f"Download directory: {download_dir}")

        for i in range(min(args.download_objects, results["objects_uploaded"])):
            object_key = f"{args.object_prefix}{i + 1}.txt"
            output_path = os.path.join(download_dir, object_key)

            if args.use_boto3:
                data = get_object_boto3(s3_client, bucket_name, object_key)
                if data:
                    with open(output_path, "wb") as f:
                        f.write(data)
                    results["objects_downloaded"] += 1
            else:
                success = get_object_awscli(args.endpoint_url, bucket_name, object_key, output_path, args.profile)
                if success:
                    results["objects_downloaded"] += 1

        log.info(f"Downloaded {results['objects_downloaded']} objects to {download_dir}")

    # Summary
    log.info("=" * 80)
    log.info("WORKFLOW SUMMARY")
    log.info("=" * 80)
    log.info(f"Users created:      {results['users_created']}")
    log.info(f"Buckets created:    {results['buckets_created']}")
    log.info(f"Objects uploaded:   {results['objects_uploaded']}")
    log.info(f"Objects downloaded: {results['objects_downloaded']}")
    log.info("=" * 80)

    return True


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Perform RGW operations using AWS CLI and boto3",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Standard mode with existing credentials
  %(prog)s --endpoint-url http://rgw:8080 --access-key KEY --secret-key SECRET --use-boto3

  # OCP mode with auto-discovery and user creation
  %(prog)s --ocp-mode --create-user --use-boto3

  # OCP mode with specific namespace
  %(prog)s --ocp-mode --create-user --namespace openshift-storage --use-boto3

  # Create users and buckets only (no objects)
  %(prog)s --endpoint-url http://rgw:8080 --access-key KEY --secret-key SECRET \\
           --create-buckets 5 --upload-objects 0 --use-boto3
        """,
    )

    # OCP/ODF Mode
    ocp_group = parser.add_argument_group("OCP/ODF Options")
    ocp_group.add_argument(
        "--ocp-mode",
        action="store_true",
        help="Enable OCP mode with auto-discovery of RGW endpoint",
    )

    ocp_group.add_argument(
        "--create-user",
        action="store_true",
        help="Create RGW user via radosgw-admin (requires OCP mode or pod/namespace)",
    )

    ocp_group.add_argument(
        "--rgw-user",
        help="RGW user ID to create (default: auto-generate)",
    )
    add_rgw_site_args(parser, group=ocp_group)
    add_kubeconfig_arg(parser, group=ocp_group)

    # Connection parameters
    parser.add_argument("--endpoint-url", "-e", help="RGW endpoint URL (required unless --ocp-mode)")

    parser.add_argument("--access-key", "-a", help="Access key for authentication")

    parser.add_argument("--secret-key", "-k", help="Secret key for authentication")

    parser.add_argument(
        "--profile", "-p", default="default", help="AWS CLI profile to use (default: default)"
    )

    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region (default: us-east-1)")

    parser.add_argument(
        "--no-verify-ssl", action="store_true", help="Do not verify SSL certificates"
    )

    # User creation parameters
    parser.add_argument(
        "--create-users",
        type=int,
        default=10,
        help="Number of RGW users to create (default: 10, 0 to skip)",
    )

    parser.add_argument("--user-prefix", default="testuser", help="Prefix for user IDs (default: testuser)")

    parser.add_argument(
        "--include-email", action="store_true", help="Include email addresses for created users"
    )

    parser.add_argument(
        "--pod-name", help="Name of ceph-tools pod (required for user creation via OCP)"
    )

    parser.add_argument(
        "--namespace", "-n", help="Namespace of ceph-tools pod (required for user creation via OCP)"
    )

    parser.add_argument(
        "--save-credentials", help="Save created user credentials to JSON file"
    )

    # Bucket operations
    parser.add_argument(
        "--create-buckets",
        type=int,
        default=10,
        help="Number of buckets to create (default: 10, 0 to skip)",
    )

    parser.add_argument(
        "--bucket-prefix", default="test-bucket-", help="Prefix for bucket names (default: test-bucket-)"
    )

    parser.add_argument(
        "--list-buckets", action="store_true", default=True, help="List all buckets (default: True)"
    )

    # Object operations
    parser.add_argument(
        "--upload-objects",
        type=int,
        default=10,
        help="Number of objects to upload to first bucket (default: 10, 0 to skip)",
    )

    parser.add_argument(
        "--download-objects",
        type=int,
        default=10,
        help="Number of objects to download from first bucket (default: 10, 0 to skip)",
    )

    parser.add_argument(
        "--object-prefix", default="test-object-", help="Prefix for object names (default: test-object-)"
    )

    parser.add_argument(
        "--list-objects", action="store_true", default=True, help="List objects in bucket (default: True)"
    )

    parser.add_argument("--download-dir", help="Directory to download objects to (default: temp directory)")

    # Execution options
    parser.add_argument(
        "--use-boto3",
        action="store_true",
        help="Use boto3 library instead of AWS CLI (requires boto3 installed)",
    )

    parser.add_argument(
        "--log-level",
        "-l",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Set the logging level (default: INFO)",
    )

    args = parser.parse_args()

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    # Set log level
    log.setLevel(getattr(logging, args.log_level))

    # Validate OCP mode
    if args.ocp_mode:
        # In OCP mode, endpoint and credentials can be auto-discovered
        pass
    else:
        # In standard mode, endpoint is required
        if not args.endpoint_url:
            parser.error("--endpoint-url is required (or use --ocp-mode for auto-discovery)")

    # Validate authentication for boto3
    if args.use_boto3 and not args.ocp_mode and not args.create_user:
        if not args.access_key or not args.secret_key:
            parser.error(
                "--access-key and --secret-key are required when using --use-boto3 "
                "(or use --ocp-mode --create-user)"
            )

    # Validate create-user requirements
    if args.create_user and not args.ocp_mode:
        if not args.pod_name or not args.namespace:
            parser.error(
                "--create-user requires either --ocp-mode (auto-discovery) "
                "or both --pod-name and --namespace"
            )

    # OCP mode discovers the tools pod inside run_workflow.
    if args.create_users > 0 and not args.ocp_mode:
        if args.pod_name and not args.namespace:
            parser.error("--namespace is required when --pod-name is specified")
        if args.namespace and not args.pod_name:
            parser.error("--pod-name is required when --namespace is specified")

    # Run workflow
    try:
        success = run_workflow(args)
        if success:
            log.info("RGW operations completed successfully")
            sys.exit(0)
        else:
            log.error("RGW operations failed")
            sys.exit(1)
    except KeyboardInterrupt:
        log.warning("Operation interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"Unexpected error: {str(e)}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
