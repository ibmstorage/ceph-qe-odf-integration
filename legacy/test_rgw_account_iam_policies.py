#!/usr/bin/env python3
"""
Test script for RGW Account operations with IAM users and policy attachments
Creates RGW account, root user, IAM users with policies, and validates permissions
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
from rgw_admin import add_rgw_site_args, rgw_realm_cmd_args

import boto3
from botocore.exceptions import ClientError

# Configure logging
log = logging.getLogger(__name__)


def describe_client_error(error):
    """Keep malformed RGW errors visible without masking them with KeyError."""
    response = error.response or {}
    detail = response.get("Error") or response
    metadata = response.get("ResponseMetadata") or {}
    return (
        f"{detail.get('Code', 'Unknown')}: {detail.get('Message', str(error))}; "
        f"HTTP={metadata.get('HTTPStatusCode', 'unknown')} "
        f"request_id={metadata.get('RequestId', 'unknown')}; "
        f"response={json.dumps(response, default=str)[:4096]}"
    )


def results_exit_code(results):
    checks = [value for result in results for key, value in result.items()
              if key not in {"user", "service"}]
    return 0 if checks and all(value is True for value in checks) else 1


class RGWAccountTestException(Exception):
    """Custom exception for RGW account test failures"""
    pass


class OCPRGWAccountManager:
    """Manage RGW accounts on OCP using oc utility"""

    def __init__(self, namespace="openshift-storage", rgw_realm=None, rgw_zonegroup=None, rgw_zone=None):
        """
        Initialize OCP RGW account manager

        Args:
            namespace: OCP namespace where Ceph/RGW is deployed
            rgw_realm: RGW realm for radosgw-admin
        """
        self.namespace = namespace
        self.rgw_zonegroup = rgw_zonegroup
        self.rgw_zone = rgw_zone
        self.rgw_realm = rgw_realm
        self.created_accounts = []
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
                raise RGWAccountTestException("Toolbox pod not found")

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
                raise RGWAccountTestException(f"radosgw-admin failed: {result.stderr}")
        except subprocess.TimeoutExpired:
            log.error("radosgw-admin command timed out")
            raise RGWAccountTestException("radosgw-admin command timed out")
        except Exception as e:
            log.error(f"Error executing radosgw-admin: {e}")
            raise RGWAccountTestException(f"radosgw-admin execution failed: {e}")

    def create_account(self, account_name, email=None):
        """
        Create RGW account

        Args:
            account_name: Account name/ID
            email: Email for the account (optional)

        Returns:
            Dictionary containing account info
        """
        log.info(f"Creating RGW account: {account_name}")

        cmd_args = [
            "account", "create",
            "--account-name", account_name,
        ]
        cmd_args.extend(rgw_realm_cmd_args(self.rgw_realm))

        if email:
            cmd_args.extend(["--email", email])

        try:
            output = self.exec_radosgw_admin(cmd_args)
            account_info = json.loads(output)
            self.account_id = account_info["id"]
            self.created_accounts.append(self.account_id)
            log.info(f"Account created successfully: {account_name}")
            return account_info
        except json.JSONDecodeError as e:
            log.error(f"Failed to parse account creation output: {e}")
            raise RGWAccountTestException(f"Failed to parse account creation output: {e}")

    def create_user(self, user_id, account_id, display_name=None, email=None,
                    access_key=None, secret_key=None, account_root=False):
        """
        Create RGW user under an account

        Args:
            user_id: User ID
            account_id: Account ID to create user under
            display_name: Display name (optional)
            email: Email address (optional)
            access_key: Specific access key (optional)
            secret_key: Specific secret key (optional)
            account_root: Mark user as account root (default: False)

        Returns:
            Dictionary containing user info including access_key and secret_key
        """
        log.info(f"Creating RGW user: {user_id} under account: {account_id}")

        if not display_name:
            display_name = f"User {user_id}"

        cmd_args = [
            "user", "create",
            "--uid", user_id,
            "--display-name", display_name,
            "--account-id", account_id,
        ]
        cmd_args.extend(rgw_realm_cmd_args(self.rgw_realm))

        if email:
            cmd_args.extend(["--email", email])

        if access_key:
            cmd_args.extend(["--access-key", access_key])

        if secret_key:
            cmd_args.extend(["--secret", secret_key])

        if account_root:
            cmd_args.append("--account-root")

        try:
            log.info(cmd_args)
            output = self.exec_radosgw_admin(cmd_args)
            user_info = json.loads(output)

            # Extract credentials
            access_key = user_info.get("keys", [{}])[0].get("access_key")
            secret_key = user_info.get("keys", [{}])[0].get("secret_key")

            log.info(f"User created successfully: {user_id}")
            log.info(f"Access Key: {access_key[:10] if access_key else 'None'}...")

            return {
                "user_id": user_id,
                "access_key": access_key,
                "secret_key": secret_key,
                "display_name": display_name,
                "email": email,
                "account_id": account_id,
                "full_info": user_info
            }

        except json.JSONDecodeError as e:
            log.error(f"Failed to parse user creation output: {e}")
            raise RGWAccountTestException(f"Failed to parse user creation output: {e}")

    def get_account_info(self, account_id):
        """Get information about an RGW account"""
        log.info(f"Getting info for account: {account_id}")

        try:
            output = self.exec_radosgw_admin(["account", "info", "--account-id", account_id])
            return json.loads(output)
        except Exception as e:
            log.error(f"Failed to get account info: {e}")
            return None

    def delete_account(self, account_id, purge_data=True):
        """
        Delete RGW account

        Args:
            account_id: Account ID to delete
            purge_data: If True, also purge account's data
        """
        log.info(f"Deleting RGW account: {account_id}")

        cmd_args = ["account", "rm", "--account-id", account_id] + rgw_realm_cmd_args(self.rgw_realm)
        if purge_data:
            cmd_args.append("--purge-data")

        try:
            self.exec_radosgw_admin(cmd_args)
            log.info(f"Account deleted successfully: {account_id}")
            if account_id in self.created_accounts:
                self.created_accounts.remove(account_id)
        except Exception as e:
            log.warning(f"Error deleting account {account_id}: {e}")

    def cleanup_accounts(self):
        """Delete all created accounts"""
        log.info("Cleaning up created RGW accounts")
        for account_id in list(self.created_accounts):
            self.delete_account(account_id, purge_data=True)

    def get_rgw_endpoint(self):
        """
        Auto-discover RGW endpoint from OCP routes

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

                # Find RGW route (ODF routes may not include "rgw" in the name)
                for item in routes.get("items", []):
                    route_name = item.get("metadata", {}).get("name", "").lower()
                    spec = item.get("spec", {})
                    to_name = spec.get("to", {}).get("name", "").lower()
                    host = spec.get("host", "")
                    if not host:
                        continue
                    if any(
                        keyword in route_name or keyword in to_name
                        for keyword in ("rgw", "cephobjectstore", "objectstore")
                    ):
                        tls = spec.get("tls")
                        protocol = "https" if tls else "http"
                        endpoint_url = f"{protocol}://{host}"
                        log.info(f"Discovered RGW endpoint: {endpoint_url}")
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


class RGWAccountIAMTest:
    """Test RGW account with IAM users and policies"""

    def __init__(self, endpoint_url, root_access_key, root_secret_key,
                 region="us-east-1", account_manager=None, verify_ssl=False):
        """
        Initialize RGW account IAM test

        Args:
            endpoint_url: RGW endpoint URL
            root_access_key: Account root user access key
            root_secret_key: Account root user secret key
            region: AWS region (default: us-east-1)
            account_manager: OCPRGWAccountManager instance (optional)
            verify_ssl: Verify SSL certificates (default: False)
        """
        self.endpoint_url = endpoint_url
        self.verify_ssl = verify_ssl
        self.root_access_key = root_access_key
        self.root_secret_key = root_secret_key
        self.region = region
        self.account_manager = account_manager

        # Initialize clients with root user credentials
        self.iam_client = self._get_iam_client()
        self.s3_client = self._get_s3_client()
        self.sns_client = self._get_sns_client()

        # Track created resources
        self.created_iam_users = []
        self.created_buckets = []
        self.created_topics = []
        self.iam_user_credentials = {}

    def _get_iam_client(self, credentials=None):
        """Create IAM client"""
        if credentials:
            return boto3.client(
                'iam',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=credentials['access_key'],
                aws_secret_access_key=credentials['secret_key'],
                region_name=self.region,
                verify=self.verify_ssl
            )
        else:
            return boto3.client(
                'iam',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self.root_access_key,
                aws_secret_access_key=self.root_secret_key,
                region_name=self.region,
                verify=self.verify_ssl
            )

    def _get_s3_client(self, credentials=None):
        """Create S3 client"""
        if credentials:
            return boto3.client(
                's3',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=credentials['access_key'],
                aws_secret_access_key=credentials['secret_key'],
                region_name=self.region,
                verify=self.verify_ssl
            )
        else:
            return boto3.client(
                's3',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self.root_access_key,
                aws_secret_access_key=self.root_secret_key,
                region_name=self.region,
                verify=self.verify_ssl
            )

    def _get_sns_client(self, credentials=None):
        """Create SNS client"""
        if credentials:
            return boto3.client(
                'sns',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=credentials['access_key'],
                aws_secret_access_key=credentials['secret_key'],
                region_name=self.region,
                verify=self.verify_ssl
            )
        else:
            return boto3.client(
                'sns',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self.root_access_key,
                aws_secret_access_key=self.root_secret_key,
                region_name=self.region,
                verify=self.verify_ssl
            )

    def create_iam_user(self, user_name):
        """
        Create IAM user

        Args:
            user_name: Name of IAM user to create

        Returns:
            User information
        """
        log.info(f"Creating IAM user: {user_name}")

        try:
            response = self.iam_client.create_user(UserName=user_name)
            self.created_iam_users.append(user_name)
            log.info(f"IAM user created successfully: {user_name}")
            return response['User']
        except ClientError as e:
            log.error(f"Failed to create IAM user {user_name}: {e}")
            raise RGWAccountTestException(f"IAM user creation failed: {e}")

    def create_access_key(self, user_name):
        """
        Create access key for IAM user

        Args:
            user_name: IAM user name

        Returns:
            Access key credentials
        """
        log.info(f"Creating access key for IAM user: {user_name}")

        try:
            response = self.iam_client.create_access_key(UserName=user_name)
            access_key = response['AccessKey']

            credentials = {
                'access_key': access_key['AccessKeyId'],
                'secret_key': access_key['SecretAccessKey'],
                'user_name': user_name
            }

            self.iam_user_credentials[user_name] = credentials

            log.info(f"Access key created for {user_name}")
            log.info(f"Access Key: {credentials['access_key'][:10]}...")

            return credentials
        except ClientError as e:
            log.error(f"Failed to create access key for {user_name}: {e}")
            raise RGWAccountTestException(f"Access key creation failed: {e}")

    def attach_user_policy(self, user_name, policy_arn):
        """
        Attach managed policy to IAM user

        Args:
            user_name: IAM user name
            policy_arn: ARN of policy to attach
        """
        log.info(f"Attaching policy {policy_arn} to user {user_name}")

        try:
            self.iam_client.attach_user_policy(
                UserName=user_name,
                PolicyArn=policy_arn
            )
            log.info(f"Policy attached successfully")
            # Wait for policy to propagate
            time.sleep(2)
        except ClientError as e:
            log.error(f"Failed to attach policy {policy_arn} to {user_name}: {e}")
            raise RGWAccountTestException(f"Policy attachment failed: {e}")

    def get_managed_policy_arns(self):
        """Get ARNs for commonly used managed policies"""
        return {
            "AmazonS3FullAccess": "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            "AmazonSNSFullAccess": "arn:aws:iam::aws:policy/AmazonSNSFullAccess"
        }

    def test_s3_operations(self, credentials, user_name):
        """
        Test S3 operations with IAM user credentials

        Args:
            credentials: IAM user credentials
            user_name: IAM user name for logging

        Returns:
            Test results dictionary
        """
        log.info(f"Testing S3 operations for IAM user: {user_name}")

        s3 = self._get_s3_client(credentials)
        bucket_name = f"test-bucket-{user_name.lower()}-{int(time.time())}"
        object_key = f"test-object-{int(time.time())}.txt"
        test_data = f"Test data for {user_name} at {datetime.now()}"

        results = {
            "user": user_name,
            "service": "S3",
            "create_bucket": False,
            "put_object": False,
            "get_object": False,
            "list_buckets": False,
            "delete_object": False,
            "delete_bucket": False
        }

        # Test CreateBucket
        try:
            log.info(f"  Testing CreateBucket: {bucket_name}")
            s3.create_bucket(Bucket=bucket_name)
            self.created_buckets.append(bucket_name)
            results["create_bucket"] = True
            log.info(f"  ✓ CreateBucket successful")
        except ClientError as e:
            log.warning(f"  ✗ CreateBucket failed: {describe_client_error(e)}")

        # Test PutObject
        try:
            log.info(f"  Testing PutObject: {object_key}")
            s3.put_object(
                Bucket=bucket_name,
                Key=object_key,
                Body=test_data.encode('utf-8')
            )
            results["put_object"] = True
            log.info(f"  ✓ PutObject successful")
        except ClientError as e:
            log.warning(f"  ✗ PutObject failed: {describe_client_error(e)}")

        # Test GetObject
        try:
            log.info(f"  Testing GetObject: {object_key}")
            response = s3.get_object(Bucket=bucket_name, Key=object_key)
            retrieved_data = response['Body'].read().decode('utf-8')
            if retrieved_data == test_data:
                results["get_object"] = True
                log.info(f"  ✓ GetObject successful")
            else:
                log.warning(f"  ✗ GetObject data mismatch")
        except ClientError as e:
            log.warning(f"  ✗ GetObject failed: {describe_client_error(e)}")

        # Test ListBuckets
        try:
            log.info(f"  Testing ListBuckets")
            response = s3.list_buckets()
            if 'Buckets' in response:
                results["list_buckets"] = True
                log.info(f"  ✓ ListBuckets successful ({len(response['Buckets'])} buckets)")
        except ClientError as e:
            log.warning(f"  ✗ ListBuckets failed: {describe_client_error(e)}")

        # Test DeleteObject
        try:
            log.info(f"  Testing DeleteObject: {object_key}")
            s3.delete_object(Bucket=bucket_name, Key=object_key)
            results["delete_object"] = True
            log.info(f"  ✓ DeleteObject successful")
        except ClientError as e:
            log.warning(f"  ✗ DeleteObject failed: {describe_client_error(e)}")

        # Test DeleteBucket
        try:
            log.info(f"  Testing DeleteBucket: {bucket_name}")
            s3.delete_bucket(Bucket=bucket_name)
            if bucket_name in self.created_buckets:
                self.created_buckets.remove(bucket_name)
            results["delete_bucket"] = True
            log.info(f"  ✓ DeleteBucket successful")
        except ClientError as e:
            log.warning(f"  ✗ DeleteBucket failed: {describe_client_error(e)}")

        return results

    def test_sns_operations(self, credentials, user_name):
        """
        Test SNS operations with IAM user credentials

        Args:
            credentials: IAM user credentials
            user_name: IAM user name for logging

        Returns:
            Test results dictionary
        """
        log.info(f"Testing SNS operations for IAM user: {user_name}")

        sns = self._get_sns_client(credentials)
        topic_name = f"test-topic-{user_name.lower()}-{int(time.time())}"

        results = {
            "user": user_name,
            "service": "SNS",
            "create_topic": False,
            "list_topics": False,
            "subscribe_notification": False,
            "emit_object_event": False,
            "delete_topic": False
        }

        topic_arn = None

        # Test CreateTopic
        try:
            log.info(f"  Testing CreateTopic: {topic_name}")
            response = sns.create_topic(Name=topic_name)
            topic_arn = response['TopicArn']
            self.created_topics.append(topic_arn)
            results["create_topic"] = True
            log.info(f"  ✓ CreateTopic successful")
            log.info(f"  Topic ARN: {topic_arn}")
        except ClientError as e:
            log.warning(f"  ✗ CreateTopic failed: {describe_client_error(e)}")

        # Test ListTopics
        try:
            log.info(f"  Testing ListTopics")
            response = sns.list_topics()
            if 'Topics' in response:
                results["list_topics"] = True
                log.info(f"  ✓ ListTopics successful ({len(response['Topics'])} topics)")
        except ClientError as e:
            log.warning(f"  ✗ ListTopics failed: {describe_client_error(e)}")

        # RGW topics receive bucket events; they do not implement AWS SNS Publish.
        if topic_arn:
            s3 = self._get_s3_client(credentials)
            bucket = f"iam-notify-{time.time_ns()}"
            key = "notification-test.txt"
            created = False
            try:
                s3.create_bucket(Bucket=bucket)
                created = True
                self.created_buckets.append(bucket)
                config = {"TopicConfigurations": [{
                    "Id": "iam-notification", "TopicArn": topic_arn,
                    "Events": ["s3:ObjectCreated:*"],
                }]}
                s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration=config)
                observed = s3.get_bucket_notification_configuration(Bucket=bucket)
                results["subscribe_notification"] = any(
                    item.get("TopicArn") == topic_arn and "s3:ObjectCreated:*" in item.get("Events", [])
                    for item in observed.get("TopicConfigurations", [])
                )
                s3.put_object(Bucket=bucket, Key=key, Body=b"RGW notification event")
                results["emit_object_event"] = True
            except ClientError as e:
                log.warning("Notification test failed: %s", describe_client_error(e))
            finally:
                if created:
                    # Clear subscriptions before deleting the topic, even after failure.
                    try:
                        s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration={})
                        s3.delete_object(Bucket=bucket, Key=key)
                        s3.delete_bucket(Bucket=bucket)
                        self.created_buckets.remove(bucket)
                    except ClientError as e:
                        log.warning("Notification bucket cleanup failed: %s", describe_client_error(e))

        # Test DeleteTopic
        if topic_arn:
            try:
                log.info(f"  Testing DeleteTopic")
                sns.delete_topic(TopicArn=topic_arn)
                if topic_arn in self.created_topics:
                    self.created_topics.remove(topic_arn)
                results["delete_topic"] = True
                log.info(f"  ✓ DeleteTopic successful")
            except ClientError as e:
                log.warning(f"  ✗ DeleteTopic failed: {describe_client_error(e)}")

        return results

    def cleanup(self):
        """Clean up created resources"""
        log.info("=" * 80)
        log.info("Cleaning up resources")
        log.info("=" * 80)

        # Delete SNS topics
        for topic_arn in list(self.created_topics):
            try:
                log.info(f"Deleting SNS topic: {topic_arn}")
                self.sns_client.delete_topic(TopicArn=topic_arn)
                self.created_topics.remove(topic_arn)
                log.info(f"  Topic deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting topic: {e}")

        # Delete S3 buckets
        for bucket in list(self.created_buckets):
            try:
                log.info(f"Deleting bucket: {bucket}")
                # Delete objects first
                try:
                    response = self.s3_client.list_objects_v2(Bucket=bucket)
                    if 'Contents' in response:
                        for obj in response['Contents']:
                            self.s3_client.delete_object(Bucket=bucket, Key=obj['Key'])
                except Exception:
                    pass

                self.s3_client.delete_bucket(Bucket=bucket)
                self.created_buckets.remove(bucket)
                log.info(f"  Bucket deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting bucket: {e}")

        # Detach policies and delete IAM users
        for user_name in list(self.created_iam_users):
            try:
                log.info(f"Deleting IAM user: {user_name}")

                # Detach all managed policies
                try:
                    response = self.iam_client.list_attached_user_policies(UserName=user_name)
                    for policy in response.get('AttachedPolicies', []):
                        self.iam_client.detach_user_policy(
                            UserName=user_name,
                            PolicyArn=policy['PolicyArn']
                        )
                        log.info(f"  Detached policy: {policy['PolicyName']}")
                except Exception as e:
                    log.warning(f"  Error detaching policies: {e}")

                # Delete access keys
                try:
                    response = self.iam_client.list_access_keys(UserName=user_name)
                    for key in response.get('AccessKeyMetadata', []):
                        self.iam_client.delete_access_key(
                            UserName=user_name,
                            AccessKeyId=key['AccessKeyId']
                        )
                        log.info(f"  Deleted access key: {key['AccessKeyId'][:10]}...")
                except Exception as e:
                    log.warning(f"  Error deleting access keys: {e}")

                # Delete user
                self.iam_client.delete_user(UserName=user_name)
                self.created_iam_users.remove(user_name)
                log.info(f"  User deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting user {user_name}: {e}")

    def print_summary(self, s3_results, sns_results):
        """Print test summary"""
        log.info("=" * 80)
        log.info("TEST SUMMARY")
        log.info("=" * 80)

        log.info("\nS3 Operations Tests:")
        for result in s3_results:
            log.info(f"\n  {result['user']}:")
            log.info(f"    CreateBucket:  {'✓ PASS' if result['create_bucket'] else '✗ FAIL'}")
            log.info(f"    PutObject:     {'✓ PASS' if result['put_object'] else '✗ FAIL'}")
            log.info(f"    GetObject:     {'✓ PASS' if result['get_object'] else '✗ FAIL'}")
            log.info(f"    ListBuckets:   {'✓ PASS' if result['list_buckets'] else '✗ FAIL'}")
            log.info(f"    DeleteObject:  {'✓ PASS' if result['delete_object'] else '✗ FAIL'}")
            log.info(f"    DeleteBucket:  {'✓ PASS' if result['delete_bucket'] else '✗ FAIL'}")

        log.info("\nSNS Operations Tests:")
        for result in sns_results:
            log.info(f"\n  {result['user']}:")
            log.info(f"    CreateTopic:   {'✓ PASS' if result['create_topic'] else '✗ FAIL'}")
            log.info(f"    ListTopics:    {'✓ PASS' if result['list_topics'] else '✗ FAIL'}")
            log.info(f"    Subscribe:     {'✓ PASS' if result['subscribe_notification'] else '✗ FAIL'}")
            log.info(f"    Object event:  {'✓ PASS' if result['emit_object_event'] else '✗ FAIL'}")
            log.info(f"    DeleteTopic:   {'✓ PASS' if result['delete_topic'] else '✗ FAIL'}")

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
        description='Test RGW Account with IAM users and policy attachments',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Standard mode (requires endpoint URL)
  %(prog)s --endpoint-url https://rgw.example.com

  # OCP mode (auto-discovers endpoint)
  %(prog)s --ocp-mode --ocp-namespace openshift-storage

  # OCP mode with custom namespace
  %(prog)s --ocp-mode --ocp-namespace rook-ceph
        """
    )
    parser.add_argument(
        '--ocp-mode',
        action='store_true',
        help='Enable OCP mode (auto-discovers RGW endpoint from routes/services)'
    )
    parser.add_argument(
        '--endpoint-url',
        help='RGW endpoint URL (required unless --ocp-mode is used)'
    )
    parser.add_argument(
        '--ocp-namespace',
        default='openshift-storage',
        help='OCP namespace for Ceph/RGW (default: openshift-storage)'
    )
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)
    parser.add_argument(
        '--account-name',
        help='Custom account name (default: auto-generated)'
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
        '--no-cleanup',
        action='store_true',
        help='Skip cleanup of created resources'
    )
    parser.add_argument(
        '--no-verify-ssl',
        action='store_true',
        help='Disable SSL certificate verification'
    )
    parser.add_argument(
        '--iam-user-count',
        type=int,
        default=2,
        help='Number of IAM users to create (default: 2)'
    )

    args = parser.parse_args()

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    # Validate arguments
    if not args.ocp_mode and not args.endpoint_url:
        parser.error("--endpoint-url is required unless --ocp-mode is specified")

    # Configure logging
    configure_logging(args.log_level)

    log.info("=" * 80)
    log.info("RGW Account IAM Policy Test Script")
    log.info("=" * 80)

    if args.ocp_mode:
        log.info("Mode: OCP (Auto-Discovery)")
    else:
        log.info("Mode: Standard")

    log.info(f"OCP Namespace: {args.ocp_namespace}")
    log.info(f"Region: {args.region}")
    log.info(f"IAM Users to Create: {args.iam_user_count}")
    log.info("=" * 80)

    # Disable SSL warnings for self-signed certificates
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    account_mgr = None
    test = None
    endpoint_url = args.endpoint_url

    try:
        # Initialize OCP account manager
        account_mgr = OCPRGWAccountManager(
            namespace=args.ocp_namespace,
            rgw_realm=args.rgw_realm,
            rgw_zonegroup=args.rgw_zonegroup,
            rgw_zone=args.rgw_zone,
        )

        # Check if oc is available
        if not account_mgr.check_oc_available():
            raise RGWAccountTestException("oc command not available. Install OpenShift CLI.")

        # Find toolbox pod
        if not account_mgr.find_toolbox_pod():
            raise RGWAccountTestException("Ceph toolbox pod not found.")

        # Auto-discover RGW endpoint if in OCP mode
        if args.ocp_mode:
            log.info("\n" + "=" * 80)
            log.info("Auto-discovering RGW Endpoint")
            log.info("=" * 80)

            discovered_endpoint = account_mgr.get_rgw_endpoint()
            if discovered_endpoint:
                endpoint_url = discovered_endpoint
                log.info(f"Using discovered endpoint: {endpoint_url}")
            else:
                if not args.endpoint_url:
                    raise RGWAccountTestException(
                        "Could not auto-discover RGW endpoint. Please specify --endpoint-url manually."
                    )
                else:
                    log.warning("Auto-discovery failed, using provided --endpoint-url")
                    endpoint_url = args.endpoint_url

        if not endpoint_url:
            raise RGWAccountTestException("No RGW endpoint URL available")

        log.info(f"RGW Endpoint: {endpoint_url}")

        # Create account
        log.info("\n" + "=" * 80)
        log.info("Step 1: Creating RGW Account")
        log.info("=" * 80)

        account_name = args.account_name or f"test-account-{int(time.time())}"
        account_email = f"{account_name}@example.com"

        account_info = account_mgr.create_account(
            account_name=account_name,
            email=account_email
        )
        log.info(f"Account ID: {account_name}")

        # Create root user for the account
        log.info("\n" + "=" * 80)
        log.info("Step 2: Creating Account Root User")
        log.info("=" * 80)

        root_user_id = f"{account_name}_root"
        root_user = account_mgr.create_user(
            user_id=root_user_id,
            account_id=account_info["id"],
            display_name=root_user_id,
            email=f"root-{account_email}",
            account_root=True
        )

        log.info(f"Root User ID: {root_user_id}")
        log.info(f"Root Access Key: {root_user['access_key'][:10]}...")

        # Initialize test with root user credentials
        verify_ssl = not args.no_verify_ssl
        test = RGWAccountIAMTest(
            endpoint_url=endpoint_url,
            root_access_key=root_user['access_key'],
            root_secret_key=root_user['secret_key'],
            region=args.region,
            account_manager=account_mgr,
            verify_ssl=verify_ssl
        )

        # Create IAM users
        log.info("\n" + "=" * 80)
        log.info(f"Step 3: Creating {args.iam_user_count} IAM Users")
        log.info("=" * 80)

        iam_users = []
        for i in range(1, args.iam_user_count + 1):
            user_name = f"iam-user-{i}"
            user_info = test.create_iam_user(user_name)
            iam_users.append(user_name)

        # Create access keys for IAM users
        log.info("\n" + "=" * 80)
        log.info("Step 4: Creating Access Keys for IAM Users")
        log.info("=" * 80)

        for user_name in iam_users:
            test.create_access_key(user_name)

        # Attach policies to IAM users
        log.info("\n" + "=" * 80)
        log.info("Step 5: Attaching Policies to IAM Users")
        log.info("=" * 80)

        policy_arns = test.get_managed_policy_arns()

        for user_name in iam_users:
            log.info(f"\nAttaching policies to {user_name}:")
            test.attach_user_policy(user_name, policy_arns["AmazonS3FullAccess"])
            test.attach_user_policy(user_name, policy_arns["AmazonSNSFullAccess"])

        # Test S3 operations with IAM users
        log.info("\n" + "=" * 80)
        log.info("Step 6: Testing S3 Operations with IAM Users")
        log.info("=" * 80)

        s3_results = []
        for user_name in iam_users:
            credentials = test.iam_user_credentials[user_name]
            result = test.test_s3_operations(credentials, user_name)
            s3_results.append(result)

        # Test SNS operations with IAM users
        log.info("\n" + "=" * 80)
        log.info("Step 7: Testing SNS Operations with IAM Users")
        log.info("=" * 80)

        sns_results = []
        for user_name in iam_users:
            credentials = test.iam_user_credentials[user_name]
            result = test.test_sns_operations(credentials, user_name)
            sns_results.append(result)

        # Print summary
        test.print_summary(s3_results, sns_results)

        # Cleanup
        if not args.no_cleanup:
            test.cleanup()
            account_mgr.cleanup_accounts()

        exit_code = results_exit_code(s3_results + sns_results)
        if exit_code:
            log.error("One or more IAM S3/SNS checks failed")
        else:
            log.info("\n✓ All tests completed successfully")
        return exit_code

    except Exception as e:
        log.error(f"\n✗ Test failed with error: {e}")
        log.error(traceback.format_exc())
        return 1

    finally:
        # Ensure cleanup runs even if tests fail (unless --no-cleanup)
        if not args.no_cleanup:
            if test:
                try:
                    test.cleanup()
                except Exception as e:
                    log.error(f"IAM cleanup failed: {e}")

            if account_mgr:
                try:
                    account_mgr.cleanup_accounts()
                except Exception as e:
                    log.error(f"Account cleanup failed: {e}")


if __name__ == "__main__":
    sys.exit(main())
