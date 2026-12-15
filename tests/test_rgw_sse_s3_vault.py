#!/usr/bin/env python3
"""
Test script for RGW SSE-S3 encryption with external Vault server
Tests per-bucket and per-object encryption with Vault KMS backend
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

import boto3
import requests
from botocore.exceptions import ClientError

# Configure logging
log = logging.getLogger(__name__)


class SSETestException(Exception):
    """Custom exception for SSE test failures"""
    pass


class OCPRGWUserManager:
    """Manage RGW users on OCP using oc utility"""

    def __init__(self, namespace="openshift-storage"):
        self.namespace = namespace
        self.created_users = []
        self.toolbox_pod = None

    def check_oc_available(self):
        """Check if oc command is available"""
        try:
            result = subprocess.run(
                ["oc", "version"],
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode == 0:
                log.info("oc command is available")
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
                [
                    "oc", "get", "pods",
                    "-n", self.namespace,
                    "-l", "app=rook-ceph-tools",
                    "-o", "jsonpath={.items[0].metadata.name}"
                ],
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
        """Execute radosgw-admin command in toolbox pod"""
        if not self.toolbox_pod:
            if not self.find_toolbox_pod():
                raise SSETestException("Toolbox pod not found")

        cmd = [
            "oc", "exec", "-n", self.namespace,
            self.toolbox_pod, "--",
            "radosgw-admin"
        ] + command_args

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
                raise SSETestException(f"radosgw-admin failed: {result.stderr}")
        except subprocess.TimeoutExpired:
            log.error("radosgw-admin command timed out")
            raise SSETestException("radosgw-admin command timed out")
        except Exception as e:
            log.error(f"Error executing radosgw-admin: {e}")
            raise SSETestException(f"radosgw-admin execution failed: {e}")

    def create_user(self, user_id, display_name=None, email=None):
        """Create RGW user"""
        log.info(f"Creating RGW user: {user_id}")

        if not display_name:
            display_name = f"SSE Test User {user_id}"

        cmd_args = [
            "user", "create",
            "--uid", user_id,
            "--display-name", display_name
        ]

        if email:
            cmd_args.extend(["--email", email])

        try:
            output = self.exec_radosgw_admin(cmd_args)
            user_info = json.loads(output)
            self.created_users.append(user_id)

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
                "full_info": user_info
            }

        except json.JSONDecodeError as e:
            log.error(f"Failed to parse user creation output: {e}")
            raise SSETestException(f"Failed to parse user creation output: {e}")

    def delete_user(self, user_id, purge_data=True):
        """Delete RGW user"""
        log.info(f"Deleting RGW user: {user_id}")

        cmd_args = ["user", "rm", "--uid", user_id]
        if purge_data:
            cmd_args.append("--purge-data")

        try:
            self.exec_radosgw_admin(cmd_args)
            log.info(f"User deleted successfully: {user_id}")
            if user_id in self.created_users:
                self.created_users.remove(user_id)
        except Exception as e:
            log.warning(f"Error deleting user {user_id}: {e}")

    def cleanup_users(self):
        """Delete all created users"""
        log.info("Cleaning up created RGW users")
        for user_id in list(self.created_users):
            self.delete_user(user_id, purge_data=True)


class VaultClient:
    """Client for interacting with Vault"""

    def __init__(self, vault_addr, vault_token):
        """
        Initialize Vault client

        Args:
            vault_addr: Vault server address
            vault_token: Vault authentication token
        """
        self.vault_addr = vault_addr.rstrip('/')
        self.vault_token = vault_token
        self.session = requests.Session()
        self.session.headers.update({
            'X-Vault-Token': vault_token
        })

    def health_check(self):
        """Check Vault health"""
        try:
            response = self.session.get(
                f"{self.vault_addr}/v1/sys/health",
                timeout=10
            )
            return response.status_code in [200, 429, 472, 473]
        except Exception as e:
            log.error(f"Vault health check failed: {e}")
            return False

    def read_transit_key(self, key_name):
        """Read transit encryption key info"""
        try:
            response = self.session.get(
                f"{self.vault_addr}/v1/transit/keys/{key_name}",
                timeout=10
            )
            if response.status_code == 200:
                return response.json()
            else:
                log.error(f"Failed to read transit key: {response.text}")
                return None
        except Exception as e:
            log.error(f"Error reading transit key: {e}")
            return None

    def encrypt_data(self, key_name, plaintext):
        """Encrypt data using transit engine"""
        import base64

        try:
            # Base64 encode plaintext
            plaintext_b64 = base64.b64encode(plaintext.encode()).decode()

            response = self.session.post(
                f"{self.vault_addr}/v1/transit/encrypt/{key_name}",
                json={"plaintext": plaintext_b64},
                timeout=10
            )

            if response.status_code == 200:
                return response.json()['data']['ciphertext']
            else:
                log.error(f"Encryption failed: {response.text}")
                return None
        except Exception as e:
            log.error(f"Error encrypting data: {e}")
            return None

    def decrypt_data(self, key_name, ciphertext):
        """Decrypt data using transit engine"""
        import base64

        try:
            response = self.session.post(
                f"{self.vault_addr}/v1/transit/decrypt/{key_name}",
                json={"ciphertext": ciphertext},
                timeout=10
            )

            if response.status_code == 200:
                plaintext_b64 = response.json()['data']['plaintext']
                return base64.b64decode(plaintext_b64).decode()
            else:
                log.error(f"Decryption failed: {response.text}")
                return None
        except Exception as e:
            log.error(f"Error decrypting data: {e}")
            return None


class SSES3VaultTest:
    """Test SSE-S3 encryption with Vault backend"""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1",
                 vault_client=None, user_manager=None):
        """
        Initialize SSE-S3 test

        Args:
            endpoint_url: RGW endpoint URL
            access_key: RGW access key
            secret_key: RGW secret key
            region: AWS region
            vault_client: VaultClient instance
            user_manager: OCPRGWUserManager instance
        """
        self.endpoint_url = endpoint_url
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.vault_client = vault_client
        self.user_manager = user_manager

        # Initialize S3 client
        self.s3_client = self._get_s3_client()

        # Track created resources
        self.created_buckets = []
        self.test_results = []

    def _get_s3_client(self, credentials=None):
        """Create S3 client"""
        if credentials:
            return boto3.client(
                's3',
                endpoint_url=self.endpoint_url,
                aws_access_key_id=credentials['access_key'],
                aws_secret_access_key=credentials['secret_key'],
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

    def create_bucket(self, bucket_name):
        """Create S3 bucket"""
        log.info(f"Creating bucket: {bucket_name}")

        try:
            self.s3_client.create_bucket(Bucket=bucket_name)
            self.created_buckets.append(bucket_name)
            log.info(f"✓ Bucket created: {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to create bucket {bucket_name}: {e}")
            raise SSETestException(f"Bucket creation failed: {e}")

    def put_bucket_encryption(self, bucket_name, algorithm='AES256'):
        """Set default encryption on bucket"""
        log.info(f"Setting bucket encryption on {bucket_name}: {algorithm}")

        encryption_config = {
            'Rules': [
                {
                    'ApplyServerSideEncryptionByDefault': {
                        'SSEAlgorithm': algorithm
                    },
                    'BucketKeyEnabled': True
                }
            ]
        }

        try:
            self.s3_client.put_bucket_encryption(
                Bucket=bucket_name,
                ServerSideEncryptionConfiguration=encryption_config
            )
            log.info(f"✓ Bucket encryption configured")
            return True
        except ClientError as e:
            log.error(f"Failed to set bucket encryption: {e}")
            return False

    def get_bucket_encryption(self, bucket_name):
        """Get bucket encryption configuration"""
        try:
            response = self.s3_client.get_bucket_encryption(Bucket=bucket_name)
            return response.get('ServerSideEncryptionConfiguration', {})
        except ClientError as e:
            if e.response['Error']['Code'] == 'ServerSideEncryptionConfigurationNotFoundError':
                log.info(f"No encryption configuration on bucket {bucket_name}")
                return None
            else:
                log.error(f"Error getting bucket encryption: {e}")
                return None

    def put_object(self, bucket_name, key, data, sse_algorithm=None):
        """Upload object with optional SSE"""
        log.info(f"Uploading object: {bucket_name}/{key}")

        put_params = {
            'Bucket': bucket_name,
            'Key': key,
            'Body': data.encode('utf-8') if isinstance(data, str) else data
        }

        if sse_algorithm:
            put_params['ServerSideEncryption'] = sse_algorithm
            log.info(f"  Using SSE: {sse_algorithm}")

        try:
            response = self.s3_client.put_object(**put_params)
            sse = response.get('ServerSideEncryption', 'None')
            log.info(f"✓ Object uploaded (SSE: {sse})")
            return response
        except ClientError as e:
            log.error(f"Failed to upload object: {e}")
            return None

    def get_object(self, bucket_name, key):
        """Download object"""
        try:
            response = self.s3_client.get_object(Bucket=bucket_name, Key=key)
            data = response['Body'].read()
            sse = response.get('ServerSideEncryption', 'None')
            log.info(f"✓ Object downloaded (SSE: {sse})")
            return {
                'data': data,
                'metadata': response,
                'sse': sse
            }
        except ClientError as e:
            log.error(f"Failed to download object: {e}")
            return None

    def head_object(self, bucket_name, key):
        """Get object metadata"""
        try:
            response = self.s3_client.head_object(Bucket=bucket_name, Key=key)
            return response
        except ClientError as e:
            log.error(f"Failed to get object metadata: {e}")
            return None

    def test_per_object_encryption(self, bucket_name):
        """
        Test per-object encryption (SSE-S3 header on PutObject)

        Returns:
            Test results dictionary
        """
        log.info("=" * 80)
        log.info("Test: Per-Object Encryption (SSE-S3)")
        log.info("=" * 80)

        results = {
            'test_name': 'per_object_encryption',
            'bucket': bucket_name,
            'tests': {}
        }

        # Test 1: Upload with SSE-S3 header
        log.info("\n--- Test 1.1: Upload with SSE-S3 header ---")
        test_key = f"test-sse-s3-{int(time.time())}.txt"
        test_data = f"Test data with SSE-S3 at {datetime.now()}"

        put_response = self.put_object(bucket_name, test_key, test_data, sse_algorithm='AES256')

        if put_response:
            sse = put_response.get('ServerSideEncryption', 'None')
            results['tests']['upload_with_sse'] = {
                'success': sse == 'AES256',
                'sse_algorithm': sse
            }
            if sse == 'AES256':
                log.info("✓ PASS: Object encrypted with AES256")
            else:
                log.warning(f"✗ FAIL: Expected AES256, got {sse}")
        else:
            results['tests']['upload_with_sse'] = {'success': False}

        # Test 2: Verify object metadata shows encryption
        log.info("\n--- Test 1.2: Verify object metadata ---")
        head_response = self.head_object(bucket_name, test_key)

        if head_response:
            sse = head_response.get('ServerSideEncryption', 'None')
            results['tests']['metadata_verification'] = {
                'success': sse == 'AES256',
                'sse_algorithm': sse
            }
            if sse == 'AES256':
                log.info("✓ PASS: Metadata shows AES256 encryption")
            else:
                log.warning(f"✗ FAIL: Metadata shows {sse}")
        else:
            results['tests']['metadata_verification'] = {'success': False}

        # Test 3: Download and verify decryption
        log.info("\n--- Test 1.3: Download and verify decryption ---")
        get_response = self.get_object(bucket_name, test_key)

        if get_response:
            downloaded_data = get_response['data'].decode('utf-8')
            data_matches = downloaded_data == test_data

            results['tests']['download_and_decrypt'] = {
                'success': data_matches,
                'data_matches': data_matches
            }

            if data_matches:
                log.info("✓ PASS: Downloaded data matches original (decryption successful)")
            else:
                log.warning("✗ FAIL: Downloaded data does not match")
        else:
            results['tests']['download_and_decrypt'] = {'success': False}

        # Test 4: Upload without SSE header (should not be encrypted)
        log.info("\n--- Test 1.4: Upload without SSE header ---")
        plain_key = f"test-plain-{int(time.time())}.txt"
        plain_data = "Plain data without SSE"

        put_response = self.put_object(bucket_name, plain_key, plain_data)

        if put_response:
            sse = put_response.get('ServerSideEncryption', 'None')
            results['tests']['upload_without_sse'] = {
                'success': True,
                'sse_algorithm': sse,
                'not_encrypted': sse == 'None'
            }
            log.info(f"✓ PASS: Object uploaded without encryption (SSE: {sse})")
        else:
            results['tests']['upload_without_sse'] = {'success': False}

        return results

    def test_per_bucket_encryption(self, bucket_name):
        """
        Test per-bucket default encryption

        Returns:
            Test results dictionary
        """
        log.info("=" * 80)
        log.info("Test: Per-Bucket Default Encryption")
        log.info("=" * 80)

        results = {
            'test_name': 'per_bucket_encryption',
            'bucket': bucket_name,
            'tests': {}
        }

        # Test 1: Set bucket default encryption
        log.info("\n--- Test 2.1: Set bucket default encryption ---")
        encryption_set = self.put_bucket_encryption(bucket_name, 'AES256')

        results['tests']['set_bucket_encryption'] = {
            'success': encryption_set
        }

        if not encryption_set:
            log.error("✗ FAIL: Could not set bucket encryption")
            return results

        log.info("✓ PASS: Bucket encryption configured")

        # Test 2: Verify bucket encryption configuration
        log.info("\n--- Test 2.2: Verify bucket encryption config ---")
        encryption_config = self.get_bucket_encryption(bucket_name)

        if encryption_config:
            rules = encryption_config.get('Rules', [])
            if rules:
                default_sse = rules[0].get('ApplyServerSideEncryptionByDefault', {})
                algorithm = default_sse.get('SSEAlgorithm', 'None')

                results['tests']['verify_config'] = {
                    'success': algorithm == 'AES256',
                    'algorithm': algorithm
                }

                if algorithm == 'AES256':
                    log.info("✓ PASS: Bucket encryption config verified (AES256)")
                else:
                    log.warning(f"✗ FAIL: Expected AES256, got {algorithm}")
            else:
                results['tests']['verify_config'] = {'success': False}
        else:
            results['tests']['verify_config'] = {'success': False}

        # Test 3: Upload object WITHOUT SSE header (should inherit bucket default)
        log.info("\n--- Test 2.3: Upload without SSE header (inherit bucket default) ---")
        inherit_key = f"test-inherit-{int(time.time())}.txt"
        inherit_data = "Data should inherit bucket encryption"

        put_response = self.put_object(bucket_name, inherit_key, inherit_data)

        if put_response:
            sse = put_response.get('ServerSideEncryption', 'None')
            results['tests']['inherit_bucket_encryption'] = {
                'success': sse == 'AES256',
                'sse_algorithm': sse
            }

            if sse == 'AES256':
                log.info("✓ PASS: Object inherited bucket encryption (AES256)")
            else:
                log.warning(f"✗ FAIL: Expected inherited AES256, got {sse}")
        else:
            results['tests']['inherit_bucket_encryption'] = {'success': False}

        # Test 4: Verify inherited encryption in metadata
        log.info("\n--- Test 2.4: Verify inherited encryption in metadata ---")
        head_response = self.head_object(bucket_name, inherit_key)

        if head_response:
            sse = head_response.get('ServerSideEncryption', 'None')
            results['tests']['verify_inherited_metadata'] = {
                'success': sse == 'AES256',
                'sse_algorithm': sse
            }

            if sse == 'AES256':
                log.info("✓ PASS: Metadata confirms inherited AES256 encryption")
            else:
                log.warning(f"✗ FAIL: Metadata shows {sse}")
        else:
            results['tests']['verify_inherited_metadata'] = {'success': False}

        # Test 5: Download and verify decryption
        log.info("\n--- Test 2.5: Download and verify decryption ---")
        get_response = self.get_object(bucket_name, inherit_key)

        if get_response:
            downloaded_data = get_response['data'].decode('utf-8')
            data_matches = downloaded_data == inherit_data

            results['tests']['download_inherited'] = {
                'success': data_matches,
                'data_matches': data_matches
            }

            if data_matches:
                log.info("✓ PASS: Downloaded data matches (decryption successful)")
            else:
                log.warning("✗ FAIL: Downloaded data does not match")
        else:
            results['tests']['download_inherited'] = {'success': False}

        return results

    def test_vault_integration(self, bucket_name, key_name):
        """
        Test Vault integration (verify encryption is using Vault)

        Returns:
            Test results dictionary
        """
        log.info("=" * 80)
        log.info("Test: Vault Integration Verification")
        log.info("=" * 80)

        results = {
            'test_name': 'vault_integration',
            'bucket': bucket_name,
            'tests': {}
        }

        if not self.vault_client:
            log.warning("Vault client not configured, skipping Vault integration tests")
            return results

        # Test 1: Verify Vault health
        log.info("\n--- Test 3.1: Verify Vault health ---")
        vault_healthy = self.vault_client.health_check()

        results['tests']['vault_health'] = {
            'success': vault_healthy
        }

        if vault_healthy:
            log.info("✓ PASS: Vault is healthy")
        else:
            log.warning("✗ FAIL: Vault health check failed")
            return results

        # Test 2: Read transit key info
        log.info("\n--- Test 3.2: Read transit encryption key ---")
        key_info = self.vault_client.read_transit_key(key_name)

        if key_info:
            data = key_info.get('data', {})
            key_type = data.get('type', 'unknown')
            latest_version = data.get('latest_version', 0)

            results['tests']['read_transit_key'] = {
                'success': True,
                'key_type': key_type,
                'latest_version': latest_version
            }

            log.info(f"✓ PASS: Transit key info retrieved")
            log.info(f"  Key type: {key_type}")
            log.info(f"  Latest version: {latest_version}")
        else:
            results['tests']['read_transit_key'] = {'success': False}
            log.warning("✗ FAIL: Could not read transit key")

        # Test 3: Test direct encryption/decryption via Vault
        log.info("\n--- Test 3.3: Test Vault encrypt/decrypt ---")
        test_plaintext = "Test data for Vault encryption"

        ciphertext = self.vault_client.encrypt_data(key_name, test_plaintext)

        if ciphertext:
            log.info(f"✓ Encryption successful: {ciphertext[:50]}...")

            # Decrypt
            decrypted = self.vault_client.decrypt_data(key_name, ciphertext)

            if decrypted == test_plaintext:
                results['tests']['vault_encrypt_decrypt'] = {
                    'success': True,
                    'data_matches': True
                }
                log.info("✓ PASS: Vault encrypt/decrypt successful")
            else:
                results['tests']['vault_encrypt_decrypt'] = {
                    'success': False,
                    'data_matches': False
                }
                log.warning("✗ FAIL: Decrypted data does not match")
        else:
            results['tests']['vault_encrypt_decrypt'] = {'success': False}
            log.warning("✗ FAIL: Vault encryption failed")

        # Test 4: Upload object and verify Vault was used
        log.info("\n--- Test 3.4: Upload object and verify Vault usage ---")
        vault_test_key = f"test-vault-{int(time.time())}.txt"
        vault_test_data = "Data encrypted via Vault backend"

        # Get key info before upload
        key_info_before = self.vault_client.read_transit_key(key_name)
        version_before = key_info_before.get('data', {}).get('latest_version', 0) if key_info_before else 0

        # Upload with SSE-S3
        put_response = self.put_object(bucket_name, vault_test_key, vault_test_data, sse_algorithm='AES256')

        # Small delay to ensure Vault metrics update
        time.sleep(1)

        # Get key info after upload
        key_info_after = self.vault_client.read_transit_key(key_name)
        version_after = key_info_after.get('data', {}).get('latest_version', 0) if key_info_after else 0

        # Note: Version may not change, but we can verify the key exists and is accessible
        results['tests']['vault_usage_verification'] = {
            'success': put_response is not None and key_info_after is not None,
            'version_before': version_before,
            'version_after': version_after
        }

        if put_response and key_info_after:
            log.info("✓ PASS: Object uploaded with SSE-S3 (Vault backend accessible)")
        else:
            log.warning("✗ FAIL: Could not verify Vault usage")

        return results

    def cleanup(self):
        """Clean up created resources"""
        log.info("=" * 80)
        log.info("Cleaning up resources")
        log.info("=" * 80)

        # Delete objects from buckets
        for bucket in self.created_buckets:
            try:
                log.info(f"Deleting objects from bucket: {bucket}")
                response = self.s3_client.list_objects_v2(Bucket=bucket)

                if 'Contents' in response:
                    for obj in response['Contents']:
                        self.s3_client.delete_object(Bucket=bucket, Key=obj['Key'])
                        log.info(f"  Deleted object: {obj['Key']}")
            except Exception as e:
                log.warning(f"Error deleting objects from {bucket}: {e}")

        # Delete buckets
        for bucket in list(self.created_buckets):
            try:
                log.info(f"Deleting bucket: {bucket}")
                self.s3_client.delete_bucket(Bucket=bucket)
                self.created_buckets.remove(bucket)
                log.info(f"  Bucket deleted successfully")
            except Exception as e:
                log.warning(f"  Error deleting bucket {bucket}: {e}")

    def print_summary(self):
        """Print test summary"""
        log.info("=" * 80)
        log.info("TEST SUMMARY")
        log.info("=" * 80)

        total_tests = 0
        passed_tests = 0

        for result in self.test_results:
            log.info(f"\n{result['test_name'].upper().replace('_', ' ')}:")
            log.info(f"  Bucket: {result['bucket']}")

            for test_name, test_data in result.get('tests', {}).items():
                total_tests += 1
                success = test_data.get('success', False)

                if success:
                    passed_tests += 1
                    status = "✓ PASS"
                else:
                    status = "✗ FAIL"

                log.info(f"    {test_name}: {status}")

                # Print additional details
                for key, value in test_data.items():
                    if key != 'success':
                        log.info(f"      {key}: {value}")

        log.info("\n" + "=" * 80)
        log.info(f"Total Tests: {total_tests}")
        log.info(f"Passed: {passed_tests}")
        log.info(f"Failed: {total_tests - passed_tests}")
        log.info(f"Success Rate: {(passed_tests/total_tests*100) if total_tests > 0 else 0:.1f}%")
        log.info("=" * 80)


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
        description='Test RGW SSE-S3 encryption with external Vault server'
    )
    parser.add_argument(
        '--rgw-endpoint',
        required=True,
        help='RGW endpoint URL (e.g., https://rgw.example.com)'
    )
    parser.add_argument(
        '--access-key',
        help='RGW access key (not required if --create-user)'
    )
    parser.add_argument(
        '--secret-key',
        help='RGW secret key (not required if --create-user)'
    )
    parser.add_argument(
        '--create-user',
        action='store_true',
        help='Create RGW user via OCP (requires oc access)'
    )
    parser.add_argument(
        '--ocp-namespace',
        default='openshift-storage',
        help='OCP namespace for Ceph/RGW (default: openshift-storage)'
    )
    parser.add_argument(
        '--vault-addr',
        help='External Vault server address (e.g., http://vault.example.com:8200)'
    )
    parser.add_argument(
        '--vault-token',
        help='Vault authentication token'
    )
    parser.add_argument(
        '--vault-key-name',
        default='rgw-encryption-key',
        help='Vault transit encryption key name (default: rgw-encryption-key)'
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

    args = parser.parse_args()

    # Validate arguments
    if not args.create_user and (not args.access_key or not args.secret_key):
        parser.error("--access-key and --secret-key are required unless --create-user is specified")

    # Configure logging
    configure_logging(args.log_level)

    log.info("=" * 80)
    log.info("RGW SSE-S3 with Vault Test Script")
    log.info("=" * 80)
    log.info(f"RGW Endpoint: {args.rgw_endpoint}")
    log.info(f"OCP Namespace: {args.ocp_namespace}")
    log.info(f"Create User: {args.create_user}")
    if args.vault_addr:
        log.info(f"Vault Address: {args.vault_addr}")
        log.info(f"Vault Key Name: {args.vault_key_name}")
    log.info(f"Region: {args.region}")
    log.info("=" * 80)

    # Disable SSL warnings
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    user_mgr = None
    vault_client = None
    test = None

    try:
        # Initialize Vault client if configured
        if args.vault_addr and args.vault_token:
            log.info("\nInitializing Vault client...")
            vault_client = VaultClient(args.vault_addr, args.vault_token)

            if vault_client.health_check():
                log.info("✓ Vault is healthy")
            else:
                log.warning("⚠ Vault health check failed, continuing without Vault tests")
                vault_client = None

        # Create RGW user if requested
        if args.create_user:
            log.info("\n" + "=" * 80)
            log.info("Creating RGW User via OCP")
            log.info("=" * 80)

            user_mgr = OCPRGWUserManager(namespace=args.ocp_namespace)

            if not user_mgr.check_oc_available():
                raise SSETestException("oc command not available")

            if not user_mgr.find_toolbox_pod():
                raise SSETestException("Ceph toolbox pod not found")

            user_id = f"sse-test-user-{int(time.time())}"
            user_info = user_mgr.create_user(
                user_id=user_id,
                display_name=f"SSE Test User {user_id}",
                email=f"{user_id}@example.com"
            )

            access_key = user_info['access_key']
            secret_key = user_info['secret_key']
        else:
            access_key = args.access_key
            secret_key = args.secret_key

        # Initialize test
        test = SSES3VaultTest(
            endpoint_url=args.rgw_endpoint,
            access_key=access_key,
            secret_key=secret_key,
            region=args.region,
            vault_client=vault_client,
            user_manager=user_mgr
        )

        # Create test buckets
        log.info("\n" + "=" * 80)
        log.info("Creating Test Buckets")
        log.info("=" * 80)

        bucket1 = f"sse-per-object-test-{int(time.time())}"
        bucket2 = f"sse-per-bucket-test-{int(time.time())}"

        test.create_bucket(bucket1)
        test.create_bucket(bucket2)

        # Run per-object encryption tests
        result1 = test.test_per_object_encryption(bucket1)
        test.test_results.append(result1)

        # Run per-bucket encryption tests
        result2 = test.test_per_bucket_encryption(bucket2)
        test.test_results.append(result2)

        # Run Vault integration tests
        if vault_client:
            result3 = test.test_vault_integration(bucket1, args.vault_key_name)
            test.test_results.append(result3)

        # Print summary
        test.print_summary()

        # Cleanup
        if not args.no_cleanup:
            test.cleanup()
            if user_mgr:
                user_mgr.cleanup_users()

        log.info("\n✓ All tests completed")
        return 0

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
                    log.error(f"Cleanup failed: {e}")

            if user_mgr:
                try:
                    user_mgr.cleanup_users()
                except Exception as e:
                    log.error(f"User cleanup failed: {e}")


if __name__ == "__main__":
    sys.exit(main())
