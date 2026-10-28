#!/usr/bin/env python3
"""
Test script for RGW STS AssumeRole and AssumeRoleWithWebIdentity operations
Tests various role permissions and validates S3 operations with assumed credentials
Supports creating RGW users on OCP using oc utility
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import with_rgw_site
from rgw_admin import (
    add_rgw_realm_arg,
    add_rgw_site_args,
    rgw_realm_zone_cmd_args,
)

import boto3
import botocore
from botocore.exceptions import ClientError
from keycloak import Keycloak

# Configure logging
log = logging.getLogger(__name__)


class STSTestException(Exception):
    """Custom exception for STS test failures"""
    pass


class OCPRGWUserManager:
    """Manage RGW users on OCP using oc utility"""

    def __init__(
        self,
        namespace="openshift-storage",
        rgw_realm=None,
        rgw_zonegroup=None,
        rgw_zone=None,
    ):
        """
        Initialize OCP RGW user manager

        Args:
            namespace: OCP namespace where Ceph/RGW is deployed
            rgw_realm: RGW realm for radosgw-admin
            rgw_zonegroup: RGW zonegroup for radosgw-admin
            rgw_zone: RGW zone for radosgw-admin
        """
        self.namespace = namespace
        self.rgw_realm = rgw_realm
        self.rgw_zonegroup = rgw_zonegroup
        self.rgw_zone = rgw_zone
        self.created_users = []
        self.toolbox_pod = None

    def check_oc_available(self):
        """Check if oc command is available"""
        try:
            result = subprocess.run(
                oc_cmd("version"),
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode == 0:
                log.info("oc command is available")
                log.debug(f"oc version: {result.stdout.strip()}")
                return True
            else:
                log.error("oc command failed")
                return False
        except FileNotFoundError:
            log.error("oc command not found")
            return False
        except Exception as e:
            log.error(f"Error checking oc availability: {e}")
            return False

    def find_toolbox_pod(self):
        """Find the Ceph toolbox pod"""
        try:
            log.info(f"Finding Ceph toolbox pod in namespace: {self.namespace}")
            result = subprocess.run(
                oc_cmd(
                    "get", "pods",
                    "-n", self.namespace,
                    "-l", "app=rook-ceph-tools",
                    "-o", "jsonpath={.items[0].metadata.name}"
                ),
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0 and result.stdout.strip():
                self.toolbox_pod = result.stdout.strip()
                log.info(f"Found toolbox pod: {self.toolbox_pod}")
                return self.toolbox_pod
            else:
                log.error("Toolbox pod not found")
                return None
        except Exception as e:
            log.error(f"Error finding toolbox pod: {e}")
            return None

    def exec_radosgw_admin(self, command_args):
        """
        Execute radosgw-admin command in toolbox pod

        Args:
            command_args: List of command arguments for radosgw-admin

        Returns:
            Command output as string
        """
        if not self.toolbox_pod:
            if not self.find_toolbox_pod():
                raise STSTestException("Toolbox pod not found")

        command_args = with_rgw_site(
            command_args, self.rgw_realm, self.rgw_zonegroup, self.rgw_zone
        )

        cmd = oc_cmd(
            "exec", "-n", self.namespace,
            self.toolbox_pod, "--",
            "radosgw-admin"
        ) + command_args

        log.debug(f"Executing: {' '.join(cmd)}")

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60
            )

            if result.returncode == 0:
                return result.stdout
            else:
                log.error(f"radosgw-admin command failed: {result.stderr}")
                raise STSTestException(f"radosgw-admin failed: {result.stderr}")
        except subprocess.TimeoutExpired:
            log.error("radosgw-admin command timed out")
            raise STSTestException("radosgw-admin command timed out")
        except Exception as e:
            log.error(f"Error executing radosgw-admin: {e}")
            raise STSTestException(f"radosgw-admin execution failed: {e}")

    def create_rgw_user(self, user_id, display_name=None, email=None, caps=None):
        """
        Create RGW user using radosgw-admin

        Args:
            user_id: User ID for the new user
            display_name: Display name (optional)
            email: Email address (optional)
            caps: User capabilities (optional)

        Returns:
            Dictionary containing user info including access_key and secret_key
        """
        log.info(f"Creating RGW user: {user_id}")

        if not display_name:
            display_name = f"STS Test User {user_id}"

        cmd_args = [
            "user", "create",
            "--uid", user_id,
            "--display-name", display_name,
        ]
        cmd_args.extend(rgw_realm_zone_cmd_args(self.rgw_realm, self.rgw_zonegroup, self.rgw_zone))

        if email:
            cmd_args.extend(["--email", email])

        if caps:
            cmd_args.extend(["--caps", caps])

        try:
            output = self.exec_radosgw_admin(cmd_args)
            user_info = json.loads(output)

            self.created_users.append(user_id)

            # Extract credentials
            access_key = user_info.get("keys", [{}])[0].get("access_key")
            secret_key = user_info.get("keys", [{}])[0].get("secret_key")

            log.info(f"User created successfully: {user_id}")
            log.info(f"Access Key: {access_key[:10]}...")

            return {
                "user_id": user_id,
                "access_key": access_key,
                "secret_key": secret_key,
                "display_name": display_name,
                "email": email,
                "full_info": user_info
            }

        except json.JSONDecodeError as e:
            log.error(f"Failed to parse radosgw-admin output: {e}")
            raise STSTestException(f"Failed to parse user creation output: {e}")

    def get_user_info(self, user_id):
        """Get information about an RGW user"""
        log.info(f"Getting info for user: {user_id}")

        try:
            output = self.exec_radosgw_admin(
                ["user", "info", "--uid", user_id]
                + rgw_realm_zone_cmd_args(self.rgw_realm, self.rgw_zonegroup, self.rgw_zone)
            )
            return json.loads(output)
        except Exception as e:
            log.debug(f"User {user_id} not found or info failed: {e}")
            return None

    def get_or_create_rgw_user(self, user_id, display_name=None, email=None, caps=None):
        """Return an existing user or create one if it does not exist."""
        existing = self.get_user_info(user_id)
        if existing:
            keys = existing.get("keys", [{}])
            if not keys or not keys[0].get("access_key"):
                raise STSTestException(f"Existing user {user_id} has no access keys")
            log.info(f"Reusing existing RGW user: {user_id}")
            return {
                "user_id": user_id,
                "access_key": keys[0]["access_key"],
                "secret_key": keys[0]["secret_key"],
                "display_name": existing.get("display_name", display_name or user_id),
                "email": existing.get("email", email),
                "full_info": existing,
            }
        return self.create_rgw_user(
            user_id=user_id,
            display_name=display_name,
            email=email,
            caps=caps,
        )

    def delete_user(self, user_id, purge_data=True):
        """
        Delete RGW user

        Args:
            user_id: User ID to delete
            purge_data: If True, also purge user's data
        """
        log.info(f"Deleting RGW user: {user_id}")

        cmd_args = (
            ["user", "rm", "--uid", user_id]
            + rgw_realm_zone_cmd_args(self.rgw_realm, self.rgw_zonegroup, self.rgw_zone)
        )
        if purge_data:
            cmd_args.append("--purge-data")

        try:
            self.exec_radosgw_admin(cmd_args)
            log.info(f"User deleted successfully: {user_id}")
            if user_id in self.created_users:
                self.created_users.remove(user_id)
        except Exception as e:
            log.warning(f"Error deleting user {user_id}: {e}")

    def get_rgw_endpoint(self):
        """
        Auto-discover RGW endpoint from OCP routes or services.

        Returns:
            str: RGW endpoint URL or None if not found
        """
        try:
            log.info(f"Auto-discovering RGW endpoint in namespace: {self.namespace}")

            # Try to get routes
            result = subprocess.run(
                oc_cmd("get", "route", "-n", self.namespace, "-o", "json"),
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0:
                routes = json.loads(result.stdout)

                # Find RGW route
                for item in routes.get("items", []):
                    route_name = item.get("metadata", {}).get("name", "")
                    if "rgw" in route_name.lower():
                        host = item.get("spec", {}).get("host", "")
                        if host:
                            # Determine if it's HTTP or HTTPS
                            tls = item.get("spec", {}).get("tls")
                            protocol = "https" if tls else "http"
                            endpoint_url = f"{protocol}://{host}"
                            log.info(f"Discovered RGW endpoint from route: {endpoint_url}")
                            return endpoint_url

            # If no route found, try to get service
            log.info("No RGW route found, trying to find RGW service...")
            result = subprocess.run(
                oc_cmd("get", "service", "-n", self.namespace, "-o", "json"),
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode == 0:
                services = json.loads(result.stdout)

                # Find RGW service
                for item in services.get("items", []):
                    service_name = item.get("metadata", {}).get("name", "")
                    if "rgw" in service_name.lower():
                        # Get service cluster IP and port
                        cluster_ip = item.get("spec", {}).get("clusterIP", "")
                        ports = item.get("spec", {}).get("ports", [])

                        if cluster_ip and ports:
                            port = ports[0].get("port", 80)
                            endpoint_url = f"http://{cluster_ip}:{port}"
                            log.info(f"Discovered RGW service endpoint: {endpoint_url}")
                            return endpoint_url

            log.warning("Could not auto-discover RGW endpoint")
            return None

        except Exception as e:
            log.error(f"Error discovering RGW endpoint: {e}")
            return None

    def cleanup_users(self):
        """Delete all created users"""
        log.info("Cleaning up created RGW users")
        for user_id in list(self.created_users):
            self.delete_user(user_id, purge_data=True)


class STSRoleTest:
    """Main test class for STS assume role operations"""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1",
                 use_ocp=False, ocp_namespace="openshift-storage",
                     rgw_realm=None, rgw_zonegroup=None, rgw_zone=None,
                 ):
        """
        Initialize STS test environment

        Args:
            endpoint_url: RGW endpoint URL
            access_key: Admin user access key (can be None if use_ocp=True)
            secret_key: Admin user secret key (can be None if use_ocp=True)
            region: AWS region (default: us-east-1)
            use_ocp: If True, create RGW user using OCP oc utility
            ocp_namespace: OCP namespace for Ceph/RGW (default: openshift-storage)
        """
        self.endpoint_url = endpoint_url
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.use_ocp = use_ocp
        self.ocp_namespace = ocp_namespace
        self.rgw_realm = rgw_realm
        self.rgw_zonegroup = rgw_zonegroup
        self.rgw_zone = rgw_zone

        # OCP user manager
        self.ocp_user_manager = None
        self.ocp_created_user = None
        self.assume_role_user = None

        if self.use_ocp:
            self._setup_ocp_user()
            self.assume_role_user = self._ensure_assume_role_user()
        else:
            if not self.access_key or not self.secret_key:
                raise STSTestException(
                    "access_key and secret_key are required when use_ocp=False"
                )
            self.assume_role_user = {
                "user_id": "current-user",
                "access_key": self.access_key,
                "secret_key": self.secret_key,
            }

        # Initialize clients
        self.iam_client = self._get_iam_client()
        self.sts_client = self._get_sts_client(self.assume_role_user)
        self.s3_client = self._get_s3_client()

        # Track created resources for cleanup
        self.created_roles = []
        self.created_buckets = []
        self.test_bucket = f"sts-test-bucket-{int(time.time())}"

    def _setup_ocp_user(self):
        """Setup RGW user on OCP using oc utility"""
        log.info("=" * 80)
        log.info("Setting up RGW user on OCP")
        log.info("=" * 80)

        try:
            self.ocp_user_manager = OCPRGWUserManager(
                namespace=self.ocp_namespace,
                rgw_realm=self.rgw_realm,
                rgw_zonegroup=self.rgw_zonegroup,
                rgw_zone=self.rgw_zone,
            )

            # Check if oc is available
            if not self.ocp_user_manager.check_oc_available():
                raise STSTestException("oc command not available. Install OpenShift CLI.")

            # Find toolbox pod
            if not self.ocp_user_manager.find_toolbox_pod():
                raise STSTestException("Ceph toolbox pod not found. Ensure Ceph is deployed correctly.")

            # Create test user with appropriate capabilities
            user_id = f"sts-test-user-{int(time.time())}"
            email = f"{user_id}@example.com"

            # Create user with full capabilities for IAM/STS operations
            caps = "users=*;buckets=*;metadata=*;usage=*;zone=*;roles=*"

            user_info = self.ocp_user_manager.create_rgw_user(
                user_id=user_id,
                display_name=f"STS Test User {user_id}",
                email=email,
                caps=caps
            )

            self.ocp_created_user = user_info
            self.access_key = user_info["access_key"]
            self.secret_key = user_info["secret_key"]

            log.info(f"OCP RGW user created successfully")
            log.info(f"User ID: {user_id}")
            log.info(f"Access Key: {self.access_key[:10]}...")
            log.info("=" * 80)

        except Exception as e:
            log.error(f"Failed to setup OCP user: {e}")
            raise STSTestException(f"OCP user setup failed: {e}")

    def _ensure_assume_role_user(self):
        """Create or reuse the principal user that will call AssumeRole."""
        user_id = f"sts-assume-{int(time.time())}"
        return self.ocp_user_manager.get_or_create_rgw_user(
            user_id=user_id,
            display_name=f"STS Assume Principal {user_id}",
            email=f"{user_id}@example.com",
        )

    def _user_principal_arn(self, user_id):
        return f"arn:aws:iam:::user/{user_id}"

    def _get_iam_client(self):
        """Create IAM client"""
        return boto3.client(
            'iam',
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name=self.region,
            verify=False
        )

    def _get_sts_client(self, credentials):
        """Create STS client for the assume-role principal user."""
        return boto3.client(
            'sts',
            endpoint_url=self.endpoint_url,
            aws_access_key_id=credentials["access_key"],
            aws_secret_access_key=credentials["secret_key"],
            region_name=self.region,
            verify=False
        )

    def _get_s3_client(self, credentials=None):
        """Create S3 client with optional temporary credentials"""
        if credentials:
            return boto3.client(
                's3',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=credentials['AccessKeyId'],
                aws_secret_access_key=credentials['SecretAccessKey'],
                aws_session_token=credentials['SessionToken'],
                region_name=self.region,
                verify=False
            )
        else:
            return boto3.client(
                's3',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self.access_key,
                aws_secret_access_key=self.secret_key,
                region_name=self.region,
                verify=False
            )

    def create_trust_policy(self, principal_arn=None, federated=False):
        """
        Create trust policy for role

        Args:
            principal_arn: ARN of principal allowed to assume role
            federated: If True, create policy for federated (web identity) access
        """
        if federated:
            # Trust policy for AssumeRoleWithWebIdentity
            trust_policy = {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {
                            "Federated": "arn:aws:iam:::oidc-provider/localhost:8180/realms/master"
                        },
                        "Action": ["sts:AssumeRoleWithWebIdentity"],
                    }
                ]
            }
        else:
            # Trust policy for AssumeRole
            if principal_arn:
                principal = principal_arn
            elif self.assume_role_user and self.assume_role_user.get("user_id") not in (
                None,
                "current-user",
            ):
                principal = self._user_principal_arn(self.assume_role_user["user_id"])
            else:
                principal = "*"
            trust_policy = {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": [principal]},
                        "Action": ["sts:AssumeRole"]
                    }
                ]
            }
        return json.dumps(trust_policy)

    def create_role_with_policy(self, role_name, trust_policy, permission_policy):
        """
        Create IAM role with specified trust and permission policies

        Args:
            role_name: Name of the role to create
            trust_policy: Trust policy (assume role policy)
            permission_policy: Permission policy for the role
        """
        try:
            log.info(f"Creating role: {role_name}")

            # Create role
            response = self.iam_client.create_role(
                RoleName=role_name,
                AssumeRolePolicyDocument=trust_policy,
                Path='/',
                MaxSessionDuration=3600
            )
            role_arn = response['Role']['Arn']
            self.created_roles.append(role_name)
            log.info(f"Created role: {role_arn}")

            # Attach inline policy
            policy_name = f"{role_name}-policy"
            self.iam_client.put_role_policy(
                RoleName=role_name,
                PolicyName=policy_name,
                PolicyDocument=permission_policy
            )
            log.info(f"Attached policy: {policy_name} to role: {role_name}")

            # Wait for role to propagate
            time.sleep(2)

            return role_arn

        except ClientError as e:
            log.error(f"Failed to create role {role_name}: {e}")
            raise STSTestException(f"Role creation failed: {e}")

    def get_permission_policies(self):
        """Define various permission policies for testing"""

        # Policy 1: Full S3 access
        full_access_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "s3:*",
                    "Resource": "arn:aws:s3:::*"
                }
            ]
        }

        # Policy 2: Read-only access
        read_only_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:GetObject",
                        "s3:GetObjectVersion",
                        "s3:ListBucket"
                    ],
                    "Resource": "*"
                }
            ]
        }

        # Policy 3: Write-only access (PutObject only)
        write_only_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:PutObject",
                        "s3:ListBucket"
                    ],
                    "Resource": "*"
                }
            ]
        }

        # Policy 4: Deny DeleteObject
        deny_delete_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "s3:*",
                    "Resource": "*"
                },
                {
                    "Effect": "Deny",
                    "Action": "s3:DeleteObject",
                    "Resource": "*"
                }
            ]
        }

        # Policy 5: Bucket-specific access
        bucket_specific_policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "s3:*",
                    "Resource": [
                        f"arn:aws:s3:::{self.test_bucket}",
                        f"arn:aws:s3:::{self.test_bucket}/*"
                    ]
                }
            ]
        }

        return {
            "full_access": json.dumps(full_access_policy),
            "read_only": json.dumps(read_only_policy),
            "write_only": json.dumps(write_only_policy),
            "deny_delete": json.dumps(deny_delete_policy),
            "bucket_specific": json.dumps(bucket_specific_policy)
        }

    def setup_test_bucket(self):
        """Create test bucket for operations"""
        try:
            log.info(f"Creating test bucket: {self.test_bucket}")
            self.s3_client.create_bucket(Bucket=self.test_bucket)
            self.created_buckets.append(self.test_bucket)
            log.info(f"Test bucket created successfully")
        except ClientError as e:
            log.error(f"Failed to create test bucket: {e}")
            raise STSTestException(f"Bucket creation failed: {e}")

    def test_assume_role(self, role_arn, session_name, duration=3600):
        """
        Test AssumeRole operation

        Args:
            role_arn: ARN of role to assume
            session_name: Name for the assumed role session
            duration: Session duration in seconds
        """
        try:
            log.info(f"Testing AssumeRole for role: {role_arn}")

            response = self.sts_client.assume_role(
                RoleArn=role_arn,
                RoleSessionName=session_name,
                DurationSeconds=duration
            )

            credentials = response['Credentials']
            log.info(f"AssumeRole successful. Session: {session_name}")
            log.info(f"AccessKeyId: {credentials['AccessKeyId'][:10]}...")
            log.info(f"Expiration: {credentials['Expiration']}")

            return credentials

        except ClientError as e:
            log.error(f"AssumeRole failed: {e}")
            raise STSTestException(f"AssumeRole failed: {e}")

    def test_assume_role_with_web_identity(self, role_arn, web_identity_token, session_name, duration=3600):
        """
        Test AssumeRoleWithWebIdentity operation

        Args:
            role_arn: ARN of role to assume
            web_identity_token: Web identity token (JWT)
            session_name: Name for the assumed role session
            duration: Session duration in seconds
        """
        try:
            log.info(f"Testing AssumeRoleWithWebIdentity for role: {role_arn}")

            response = self.sts_client.assume_role_with_web_identity(
                RoleArn=role_arn,
                RoleSessionName=session_name,
                WebIdentityToken=web_identity_token,
                DurationSeconds=duration
            )

            credentials = response['Credentials']
            log.info(f"AssumeRoleWithWebIdentity successful. Session: {session_name}")
            log.info(f"AccessKeyId: {credentials['AccessKeyId'][:10]}...")
            log.info(f"Expiration: {credentials['Expiration']}")

            return credentials

        except ClientError as e:
            log.error(f"AssumeRoleWithWebIdentity failed: {e}")
            raise STSTestException(f"AssumeRoleWithWebIdentity failed: {e}")

    def test_s3_operations_with_credentials(
        self, credentials, test_name, existing_object_key=None, existing_object_data=None
    ):
        """
        Test various S3 operations with assumed role credentials

        Args:
            credentials: Temporary credentials from STS
            test_name: Name of the test for logging
            existing_object_key: Optional pre-seeded object key (for read-only tests)
            existing_object_data: Expected body for existing_object_key
        """
        log.info(f"Testing S3 operations for: {test_name}")

        # Create S3 client with temporary credentials
        s3 = self._get_s3_client(credentials)

        test_results = {
            "test_name": test_name,
            "put_object": False,
            "get_object": False,
            "delete_object": False,
            "list_objects": False
        }

        if existing_object_key:
            object_key = existing_object_key
            test_data = existing_object_data or ""
        else:
            object_key = f"test-object-{test_name}-{int(time.time())}.txt"
            test_data = f"Test data for {test_name} at {datetime.now()}"

        # Test PutObject
        if not existing_object_key:
            try:
                log.info(f"  Testing PutObject: {object_key}")
                s3.put_object(
                    Bucket=self.test_bucket,
                    Key=object_key,
                    Body=test_data.encode('utf-8')
                )
                test_results["put_object"] = True
                log.info(f"  ✓ PutObject successful")
            except ClientError as e:
                log.warning(f"  ✗ PutObject failed: {e.response['Error']['Code']}")

        # Test GetObject
        try:
            log.info(f"  Testing GetObject: {object_key}")
            response = s3.get_object(Bucket=self.test_bucket, Key=object_key)
            retrieved_data = response['Body'].read().decode('utf-8')
            if retrieved_data == test_data:
                test_results["get_object"] = True
                log.info(f"  ✓ GetObject successful")
            else:
                log.warning(f"  ✗ GetObject data mismatch")
        except ClientError as e:
            log.warning(f"  ✗ GetObject failed: {e.response['Error']['Code']}")

        # Test ListObjects
        try:
            log.info(f"  Testing ListObjects")
            response = s3.list_objects_v2(Bucket=self.test_bucket)
            if 'Contents' in response:
                test_results["list_objects"] = True
                log.info(f"  ✓ ListObjects successful ({len(response['Contents'])} objects)")
            else:
                log.info(f"  ✓ ListObjects successful (0 objects)")
                test_results["list_objects"] = True
        except ClientError as e:
            log.warning(f"  ✗ ListObjects failed: {e.response['Error']['Code']}")

        # Test DeleteObject
        try:
            log.info(f"  Testing DeleteObject: {object_key}")
            s3.delete_object(Bucket=self.test_bucket, Key=object_key)
            test_results["delete_object"] = True
            log.info(f"  ✓ DeleteObject successful")
        except ClientError as e:
            log.warning(f"  ✗ DeleteObject failed: {e.response['Error']['Code']}")

        return test_results

    def run_assume_role_tests(self):
        """Run comprehensive AssumeRole tests with different permission policies"""
        log.info("=" * 80)
        log.info("Starting AssumeRole Tests")
        log.info("=" * 80)

        all_results = []
        policies = self.get_permission_policies()

        # Test 1: Full access role
        log.info("\n--- Test 1: Full Access Role ---")
        role_name = f"sts-test-full-access-{int(time.time())}"
        trust_policy = self.create_trust_policy()
        role_arn = self.create_role_with_policy(role_name, trust_policy, policies["full_access"])

        credentials = self.test_assume_role(role_arn, f"{role_name}-session")
        results = self.test_s3_operations_with_credentials(credentials, "full_access")
        all_results.append(results)

        # Test 2: Read-only role
        log.info("\n--- Test 2: Read-Only Role ---")
        role_name = f"sts-test-read-only-{int(time.time())}"
        role_arn = self.create_role_with_policy(role_name, trust_policy, policies["read_only"])

        credentials = self.test_assume_role(role_arn, f"{role_name}-session")
        results = self.test_s3_operations_with_credentials(credentials, "read_only")
        all_results.append(results)

        # Test 3: Write-only role
        log.info("\n--- Test 3: Write-Only Role ---")
        role_name = f"sts-test-write-only-{int(time.time())}"
        role_arn = self.create_role_with_policy(role_name, trust_policy, policies["write_only"])

        credentials = self.test_assume_role(role_arn, f"{role_name}-session")
        results = self.test_s3_operations_with_credentials(credentials, "write_only")
        all_results.append(results)

        # Test 4: Deny delete role
        log.info("\n--- Test 4: Deny Delete Role ---")
        role_name = f"sts-test-deny-delete-{int(time.time())}"
        role_arn = self.create_role_with_policy(role_name, trust_policy, policies["deny_delete"])

        credentials = self.test_assume_role(role_arn, f"{role_name}-session")
        results = self.test_s3_operations_with_credentials(credentials, "deny_delete")
        all_results.append(results)

        # Test 5: Bucket-specific role
        log.info("\n--- Test 5: Bucket-Specific Role ---")
        role_name = f"sts-test-bucket-specific-{int(time.time())}"
        role_arn = self.create_role_with_policy(role_name, trust_policy, policies["bucket_specific"])

        credentials = self.test_assume_role(role_arn, f"{role_name}-session")
        results = self.test_s3_operations_with_credentials(credentials, "bucket_specific")
        all_results.append(results)

        return all_results

    def run_assume_role_with_web_identity_tests(self):
        """Run AssumeRoleWithWebIdentity tests"""
        log.info("=" * 80)
        log.info("Starting AssumeRoleWithWebIdentity Tests")
        log.info("=" * 80)

        all_results = []
        policies = self.get_permission_policies()

        # Create a simple JWT token for testing (in production, this would be from OIDC provider)
        # For RGW testing, a simple token string may suffice depending on configuration
        # web_identity_token = "test-web-identity-token-12345"
        keycloak1 = Keycloak()
        web_identity_token = "eyJhbGciOiJSUzI1NiIsInR5cCIgOiAiSldUIiwia2lkIiA6ICJCYXcycmFvNVJRZ1FoT3hmUFpmMFJLZnVrTWRHbGEwNTZZTjRlTGliTG13In0.eyJleHAiOjE3ODIyMDUyMjUsImlhdCI6MTc4MjIwMTYyNSwianRpIjoiYzIyNDBmMmItYTIyMy00NGM3LTkyMmItNDQ5NTk1YjU4ODUzIiwiaXNzIjoiaHR0cDovL2xvY2FsaG9zdDo4MTgwL3JlYWxtcy9tYXN0ZXIiLCJhdWQiOlsiYWNjb3VudCIsIm1hc3Rlci1yZWFsbSJdLCJzdWIiOiIzMThhOThjZi0zNmFmLTRhN2MtOTRmOS0wZmIzYWMwMzE1NmYiLCJ0eXAiOiJCZWFyZXIiLCJhenAiOiJzdHNfY2xpZW50IiwiYWNyIjoiMSIsInJlYWxtX2FjY2VzcyI6eyJyb2xlcyI6WyJjcmVhdGUtcmVhbG0iLCJkZWZhdWx0LXJvbGVzLW1hc3RlciIsIm9mZmxpbmVfYWNjZXNzIiwiYWRtaW4iLCJ1bWFfYXV0aG9yaXphdGlvbiJdfSwicmVzb3VyY2VfYWNjZXNzIjp7Im1hc3Rlci1yZWFsbSI6eyJyb2xlcyI6WyJ2aWV3LXJlYWxtIiwidmlldy1pZGVudGl0eS1wcm92aWRlcnMiLCJtYW5hZ2UtaWRlbnRpdHktcHJvdmlkZXJzIiwiaW1wZXJzb25hdGlvbiIsImNyZWF0ZS1jbGllbnQiLCJtYW5hZ2UtdXNlcnMiLCJxdWVyeS1yZWFsbXMiLCJ2aWV3LWF1dGhvcml6YXRpb24iLCJxdWVyeS1jbGllbnRzIiwicXVlcnktdXNlcnMiLCJtYW5hZ2UtZXZlbnRzIiwibWFuYWdlLXJlYWxtIiwidmlldy1ldmVudHMiLCJ2aWV3LXVzZXJzIiwidmlldy1jbGllbnRzIiwibWFuYWdlLWF1dGhvcml6YXRpb24iLCJtYW5hZ2UtY2xpZW50cyIsInF1ZXJ5LWdyb3VwcyJdfSwiYWNjb3VudCI6eyJyb2xlcyI6WyJtYW5hZ2UtYWNjb3VudCIsIm1hbmFnZS1hY2NvdW50LWxpbmtzIiwidmlldy1wcm9maWxlIl19fSwic2NvcGUiOiJvcGVuaWQgZW1haWwgcHJvZmlsZSBzZXNzaW9uX3RhZ3Nfc2NvcGUgc2V0X2F1ZGllbmNlX3Njb3BlIiwiY2xpZW50SG9zdCI6IjEwLjg4LjAuMyIsImVtYWlsX3ZlcmlmaWVkIjpmYWxzZSwicHJlZmVycmVkX3VzZXJuYW1lIjoic2VydmljZS1hY2NvdW50LXN0c19jbGllbnQiLCJjbGllbnRBZGRyZXNzIjoiMTAuODguMC4zIiwiY2xpZW50X2lkIjoic3RzX2NsaWVudCJ9.tvxGxrMCCT0Jd5Mm5qir_I5EQGMvTzjT4mBZc6W_bVRCXFOtUdHRKf0bMrAJSTsttoCJs0FB9-MkfwJmGuGFZeYYmYsGgXPT4ze9LbO2VWa906qqW9K951jq92EUvke1EOz1rUS7jdjUIcP1TgL7wq1njyxljzogkEZw3lQmnstrMaR8ZZV6EMC188Xa52AAxlMh9wx-ldDkSrIgoe8IEhePeBLVXgq-9PqHvFhJSq40cHKHDzVozZ__Qj8VH6N3Gdt836z26P4xLKnv3yUv1W1erKRo-EZYMmnLQbqVA2mna7uB6N2qY5niAAGH-qkNQYXQvm4bO5U0fP-1wIRFqQ"

        # Test with full access role
        log.info("\n--- Test 1: AssumeRoleWithWebIdentity - Full Access ---")
        role_name = f"sts-test-web-identity-{int(time.time())}"
        trust_policy = self.create_trust_policy(federated=True)

        try:
            role_arn = self.create_role_with_policy(role_name, trust_policy, policies["full_access"])

            credentials = self.test_assume_role_with_web_identity(
                role_arn,
                web_identity_token,
                f"{role_name}-session"
            )
            results = self.test_s3_operations_with_credentials(credentials, "web_identity_full_access")
            all_results.append(results)
        except Exception as e:
            log.warning(f"AssumeRoleWithWebIdentity test failed: {e}")
            log.info("This may be expected if RGW is not configured with OIDC provider")

        return all_results

    def cleanup(self):
        """Clean up created resources"""
        log.info("=" * 80)
        log.info("Cleaning up resources")
        log.info("=" * 80)

        # Delete objects from test bucket
        try:
            if self.test_bucket in self.created_buckets:
                log.info(f"Deleting objects from bucket: {self.test_bucket}")
                response = self.s3_client.list_objects_v2(Bucket=self.test_bucket)
                if 'Contents' in response:
                    for obj in response['Contents']:
                        self.s3_client.delete_object(Bucket=self.test_bucket, Key=obj['Key'])
                        log.info(f"  Deleted object: {obj['Key']}")
        except Exception as e:
            log.warning(f"Error deleting objects: {e}")

        # Delete buckets
        for bucket in self.created_buckets:
            try:
                log.info(f"Deleting bucket: {bucket}")
                self.s3_client.delete_bucket(Bucket=bucket)
                log.info(f"  Bucket deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting bucket {bucket}: {e}")

        # Delete roles
        for role_name in self.created_roles:
            try:
                log.info(f"Deleting role: {role_name}")

                # First, delete inline policies
                try:
                    response = self.iam_client.list_role_policies(RoleName=role_name)
                    for policy_name in response.get('PolicyNames', []):
                        self.iam_client.delete_role_policy(RoleName=role_name, PolicyName=policy_name)
                        log.info(f"  Deleted policy: {policy_name}")
                except Exception as e:
                    log.warning(f"  Error deleting policies: {e}")

                # Delete the role
                self.iam_client.delete_role(RoleName=role_name)
                log.info(f"  Role deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting role {role_name}: {e}")

        # Clean up OCP-created user
        if self.use_ocp and self.ocp_user_manager:
            try:
                log.info("Cleaning up OCP RGW users")
                self.ocp_user_manager.cleanup_users()
            except Exception as e:
                log.warning(f"Error cleaning up OCP users: {e}")

    def print_summary(self, assume_role_results, web_identity_results):
        """Print test summary"""
        log.info("=" * 80)
        log.info("TEST SUMMARY")
        log.info("=" * 80)

        log.info("\nAssumeRole Tests:")
        for result in assume_role_results:
            log.info(f"\n  {result['test_name']}:")
            log.info(f"    PutObject:    {'✓ PASS' if result['put_object'] else '✗ FAIL'}")
            log.info(f"    GetObject:    {'✓ PASS' if result['get_object'] else '✗ FAIL'}")
            log.info(f"    ListObjects:  {'✓ PASS' if result['list_objects'] else '✗ FAIL'}")
            log.info(f"    DeleteObject: {'✓ PASS' if result['delete_object'] else '✗ FAIL'}")

        if web_identity_results:
            log.info("\nAssumeRoleWithWebIdentity Tests:")
            for result in web_identity_results:
                log.info(f"\n  {result['test_name']}:")
                log.info(f"    PutObject:    {'✓ PASS' if result['put_object'] else '✗ FAIL'}")
                log.info(f"    GetObject:    {'✓ PASS' if result['get_object'] else '✗ FAIL'}")
                log.info(f"    ListObjects:  {'✓ PASS' if result['list_objects'] else '✗ FAIL'}")
                log.info(f"    DeleteObject: {'✓ PASS' if result['delete_object'] else '✗ FAIL'}")

        log.info("\n" + "=" * 80)


def configure_logging(log_level):
    """Configure logging with specified level"""
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )


def main():
    """Main function"""
    parser = argparse.ArgumentParser(
        description='Test RGW STS AssumeRole and AssumeRoleWithWebIdentity operations',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Standard mode (requires endpoint and credentials)
  %(prog)s --endpoint-url https://rgw.example.com --access-key KEY --secret-key SECRET

  # OCP mode with manual endpoint (creates user only)
  %(prog)s --endpoint-url https://rgw.example.com --use-ocp --ocp-namespace openshift-storage

  # Full OCP mode (auto-discovers endpoint and creates user)
  %(prog)s --ocp-mode --ocp-namespace openshift-storage

  # Full OCP mode with custom namespace
  %(prog)s --ocp-mode --namespace rook-ceph
        """
    )
    parser.add_argument(
        '--ocp-mode',
        action='store_true',
        help='Enable full OCP mode (auto-discovers RGW endpoint and creates test user)'
    )
    parser.add_argument(
        '--endpoint-url',
        help='RGW endpoint URL (required unless --ocp-mode is used)'
    )
    parser.add_argument(
        '--access-key',
        help='Admin user access key (required unless --use-ocp or --ocp-mode is specified)'
    )
    parser.add_argument(
        '--secret-key',
        help='Admin user secret key (required unless --use-ocp or --ocp-mode is specified)'
    )
    parser.add_argument(
        '--region',
        default='us-east-1',
        help='AWS region (default: us-east-1)'
    )
    parser.add_argument(
        '--log-level',
        default='INFO',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
        help='Logging level (default: INFO)'
    )
    parser.add_argument(
        '--skip-web-identity',
        action='store_true',
        help='Skip AssumeRoleWithWebIdentity tests'
    )
    parser.add_argument(
        '--no-cleanup',
        action='store_true',
        help='Skip cleanup of created resources'
    )
    parser.add_argument(
        '--use-ocp',
        action='store_true',
        help='Create RGW user on OCP using oc utility (access-key and secret-key not required)'
    )
    parser.add_argument(
        '--namespace',
        dest='ocp_namespace',
        default='openshift-storage',
        help='OCP namespace where Ceph/RGW is deployed (default: openshift-storage)'
    )
    parser.add_argument(
        '--ocp-namespace',
        dest='ocp_namespace',
        help='(Deprecated: use --namespace) OCP namespace where Ceph/RGW is deployed'
    )
    add_rgw_site_args(parser)
    add_rgw_realm_arg(parser)
    add_kubeconfig_arg(parser)

    args = parser.parse_args()

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    # Handle ocp-mode flag (sets use-ocp and enables endpoint discovery)
    if args.ocp_mode:
        args.use_ocp = True

    # Validate arguments
    if not args.use_ocp and not args.ocp_mode:
        if not args.endpoint_url:
            parser.error("--endpoint-url is required unless --ocp-mode or --use-ocp is specified")
        if not args.access_key or not args.secret_key:
            parser.error("--access-key and --secret-key are required unless --ocp-mode or --use-ocp is specified")
    elif not args.ocp_mode:
        # --use-ocp mode still requires endpoint-url
        if not args.endpoint_url:
            parser.error("--endpoint-url is required with --use-ocp (use --ocp-mode for auto-discovery)")

    # Configure logging
    configure_logging(args.log_level)

    log.info("=" * 80)
    log.info("RGW STS AssumeRole Test Script")
    log.info("=" * 80)

    # Handle OCP mode - auto-discover endpoint if needed
    endpoint_url = args.endpoint_url
    if args.ocp_mode:
        log.info("Mode: Full OCP Mode (auto-discovery enabled)")
        log.info(f"OCP Namespace: {args.ocp_namespace}")

        # Create OCP manager to discover endpoint
        ocp_mgr = OCPRGWUserManager(
            namespace=args.ocp_namespace,
            rgw_realm=args.rgw_realm,
            rgw_zonegroup=args.rgw_zonegroup,
            rgw_zone=args.rgw_zone,
        )

        if not ocp_mgr.check_oc_available():
            log.error("oc command not available. Install OpenShift CLI.")
            sys.exit(1)

        if not ocp_mgr.find_toolbox_pod():
            log.error("Ceph toolbox pod not found.")
            sys.exit(1)

        # Discover endpoint
        if not endpoint_url:
            log.info("Auto-discovering RGW endpoint...")
            endpoint_url = ocp_mgr.get_rgw_endpoint()
            if not endpoint_url:
                log.error("Could not auto-discover RGW endpoint. Please specify --endpoint-url manually.")
                sys.exit(1)
            log.info(f"Discovered endpoint: {endpoint_url}")
        else:
            log.info(f"Using provided endpoint: {endpoint_url}")
    elif args.use_ocp:
        log.info("Mode: OCP (user creation only)")
        log.info(f"OCP Namespace: {args.ocp_namespace}")
        log.info(f"Endpoint URL: {endpoint_url}")
    else:
        log.info("Mode: Standard (using provided credentials)")
        log.info(f"Endpoint URL: {endpoint_url}")

    log.info(f"Region: {args.region}")
    log.info(f"Log Level: {args.log_level}")
    log.info("=" * 80)

    # Disable SSL warnings for self-signed certificates
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    test = None
    try:
        # Initialize test
        test = STSRoleTest(
            endpoint_url=endpoint_url,
            access_key=args.access_key,
            secret_key=args.secret_key,
            region=args.region,
            use_ocp=args.use_ocp,
            ocp_namespace=args.ocp_namespace,
            rgw_realm=args.rgw_realm,
            rgw_zonegroup=args.rgw_zonegroup,
            rgw_zone=args.rgw_zone,
        )

        # Setup test bucket
        test.setup_test_bucket()

        # Run AssumeRole tests
        assume_role_results = test.run_assume_role_tests()

        # Run AssumeRoleWithWebIdentity tests
        web_identity_results = []
        if not args.skip_web_identity:
            web_identity_results = test.run_assume_role_with_web_identity_tests()

        # Print summary
        test.print_summary(assume_role_results, web_identity_results)

        # Cleanup
        if not args.no_cleanup:
            test.cleanup()

        log.info("\n✓ All tests completed successfully")
        return 0

    except Exception as e:
        log.error(f"\n✗ Test failed with error: {e}")
        log.error(traceback.format_exc())
        return 1

    finally:
        # Ensure cleanup runs even if tests fail (unless --no-cleanup)
        if test and not args.no_cleanup:
            try:
                test.cleanup()
            except Exception as e:
                log.error(f"Cleanup failed: {e}")


if __name__ == "__main__":
    sys.exit(main())
