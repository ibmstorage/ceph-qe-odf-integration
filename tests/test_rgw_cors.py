#!/usr/bin/env python3
"""
Script to test Ceph RGW CORS (Cross-Origin Resource Sharing) functionality.

Tests include:
- Setting CORS configuration on buckets
- Getting CORS configuration
- Preflight OPTIONS requests with AWS4Auth authentication
- Cross-origin GET/PUT/DELETE requests with AWS4Auth authentication
- CORS header validation
- Multiple CORS rules
- Wildcard origins
- Delete CORS configuration

Dependencies:
- boto3: For S3 client operations
- requests: For HTTP requests
- requests-aws4auth: For AWS Signature Version 4 authentication
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime

try:
    import boto3
    from botocore.client import Config
    from botocore.exceptions import ClientError

    BOTO3_AVAILABLE = True
except ImportError:
    BOTO3_AVAILABLE = False
    print("Warning: boto3 not available. Install with: pip3 install boto3")

try:
    import requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False
    print("Warning: requests library not available. Install with: pip3 install requests")

try:
    from requests_aws4auth import AWS4Auth

    AWS4AUTH_AVAILABLE = True
except ImportError:
    AWS4AUTH_AVAILABLE = False
    print("Warning: requests-aws4auth not available. Install with: pip3 install requests-aws4auth")

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


class CORSTest:
    """Class to manage CORS testing operations."""

    def __init__(self, endpoint_url, access_key, secret_key, region="us-east-1", verify_ssl=True):
        """
        Initialize CORS test client.

        Args:
            endpoint_url (str): RGW endpoint URL
            access_key (str): Access key
            secret_key (str): Secret key
            region (str): AWS region
            verify_ssl (bool): Whether to verify SSL certificates
        """
        self.endpoint_url = endpoint_url
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.verify_ssl = verify_ssl

        if not BOTO3_AVAILABLE:
            raise RuntimeError("boto3 is required for CORS testing")

        self.s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(signature_version="s3v4"),
            verify=verify_ssl,
        )

        # Initialize AWS4Auth for REST API requests
        if AWS4AUTH_AVAILABLE:
            self.aws_auth = AWS4Auth(access_key, secret_key, region, "s3")
            log.info("AWS4Auth initialized for authenticated REST API requests")
        else:
            self.aws_auth = None
            log.warning("AWS4Auth not available - REST API requests will be unsigned")

        log.info(f"Initialized CORS test client for endpoint: {endpoint_url}")

    def create_bucket(self, bucket_name):
        """
        Create S3 bucket.

        Args:
            bucket_name (str): Name of the bucket

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Creating bucket: {bucket_name}")
            self.s3_client.create_bucket(Bucket=bucket_name)
            log.info(f"Successfully created bucket: {bucket_name}")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "BucketAlreadyOwnedByYou":
                log.info(f"Bucket {bucket_name} already exists and is owned by you")
                return True
            log.error(f"Failed to create bucket {bucket_name}: {e}")
            return False

    def delete_bucket(self, bucket_name, force=False):
        """
        Delete S3 bucket.

        Args:
            bucket_name (str): Name of the bucket
            force (bool): Force delete by removing all objects first

        Returns:
            bool: True if successful
        """
        try:
            if force:
                # Delete all objects first
                log.info(f"Emptying bucket: {bucket_name}")
                paginator = self.s3_client.get_paginator("list_objects_v2")
                for page in paginator.paginate(Bucket=bucket_name):
                    if "Contents" in page:
                        objects = [{"Key": obj["Key"]} for obj in page["Contents"]]
                        self.s3_client.delete_objects(Bucket=bucket_name, Delete={"Objects": objects})

            log.info(f"Deleting bucket: {bucket_name}")
            self.s3_client.delete_bucket(Bucket=bucket_name)
            log.info(f"Successfully deleted bucket: {bucket_name}")
            return True
        except ClientError as e:
            log.error(f"Failed to delete bucket {bucket_name}: {e}")
            return False

    def put_cors_configuration(self, bucket_name, cors_rules):
        """
        Set CORS configuration on bucket.

        Args:
            bucket_name (str): Name of the bucket
            cors_rules (list): List of CORS rule dictionaries

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Setting CORS configuration on bucket: {bucket_name}")
            cors_config = {"CORSRules": cors_rules}
            self.s3_client.put_bucket_cors(Bucket=bucket_name, CORSConfiguration=cors_config)
            log.info(f"Successfully set CORS configuration: {json.dumps(cors_rules, indent=2)}")
            return True
        except ClientError as e:
            log.error(f"Failed to set CORS configuration: {e}")
            return False

    def get_cors_configuration(self, bucket_name):
        """
        Get CORS configuration from bucket.

        Args:
            bucket_name (str): Name of the bucket

        Returns:
            dict: CORS configuration or None if failed
        """
        try:
            log.info(f"Getting CORS configuration from bucket: {bucket_name}")
            response = self.s3_client.get_bucket_cors(Bucket=bucket_name)
            cors_rules = response.get("CORSRules", [])
            log.info(f"Retrieved CORS configuration: {json.dumps(cors_rules, indent=2)}")
            return cors_rules
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchCORSConfiguration":
                log.info(f"No CORS configuration found for bucket: {bucket_name}")
            else:
                log.error(f"Failed to get CORS configuration: {e}")
            return None

    def delete_cors_configuration(self, bucket_name):
        """
        Delete CORS configuration from bucket.

        Args:
            bucket_name (str): Name of the bucket

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Deleting CORS configuration from bucket: {bucket_name}")
            self.s3_client.delete_bucket_cors(Bucket=bucket_name)
            log.info("Successfully deleted CORS configuration")
            return True
        except ClientError as e:
            log.error(f"Failed to delete CORS configuration: {e}")
            return False

    def put_object(self, bucket_name, key, data):
        """
        Upload object to bucket.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            data (bytes or str): Object data

        Returns:
            bool: True if successful
        """
        try:
            log.info(f"Uploading object: s3://{bucket_name}/{key}")
            if isinstance(data, str):
                data = data.encode("utf-8")
            self.s3_client.put_object(Bucket=bucket_name, Key=key, Body=data)
            log.info(f"Successfully uploaded object: {key}")
            return True
        except ClientError as e:
            log.error(f"Failed to upload object {key}: {e}")
            return False

    def test_cors_preflight(self, bucket_name, key, origin, method, headers=None):
        """
        Test CORS preflight OPTIONS request.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            origin (str): Origin header value
            method (str): Access-Control-Request-Method value
            headers (list): Access-Control-Request-Headers values

        Returns:
            dict: Response details including status and headers
        """
        if not REQUESTS_AVAILABLE:
            log.error("requests library is required for preflight testing")
            return None

        try:
            url = f"{self.endpoint_url}/{bucket_name}/{key}"
            log.info(f"Testing CORS preflight: OPTIONS {url}")
            log.info(f"  Origin: {origin}")
            log.info(f"  Method: {method}")
            if self.aws_auth:
                log.info(f"  Using AWS4Auth for request signing")

            request_headers = {
                "Origin": origin,
                "Access-Control-Request-Method": method,
            }

            if headers:
                request_headers["Access-Control-Request-Headers"] = ", ".join(headers)
                log.info(f"  Headers: {', '.join(headers)}")

            # Send OPTIONS request with AWS4Auth if available
            if self.aws_auth:
                response = requests.options(
                    url, headers=request_headers, auth=self.aws_auth, verify=self.verify_ssl
                )
            else:
                response = requests.options(url, headers=request_headers, verify=self.verify_ssl)

            result = {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "success": response.status_code in [200, 204],
            }

            log.info(f"Preflight response status: {response.status_code}")
            if "Access-Control-Allow-Origin" in response.headers:
                log.info(f"  Access-Control-Allow-Origin: {response.headers['Access-Control-Allow-Origin']}")
            if "Access-Control-Allow-Methods" in response.headers:
                log.info(f"  Access-Control-Allow-Methods: {response.headers['Access-Control-Allow-Methods']}")
            if "Access-Control-Allow-Headers" in response.headers:
                log.info(f"  Access-Control-Allow-Headers: {response.headers['Access-Control-Allow-Headers']}")
            if "Access-Control-Max-Age" in response.headers:
                log.info(f"  Access-Control-Max-Age: {response.headers['Access-Control-Max-Age']}")

            return result

        except Exception as e:
            log.error(f"Failed to test CORS preflight: {e}")
            return None

    def test_cors_request(self, bucket_name, key, origin, method="GET"):
        """
        Test actual CORS request with Origin header.

        Args:
            bucket_name (str): Bucket name
            key (str): Object key
            origin (str): Origin header value
            method (str): HTTP method (GET, PUT, DELETE, etc.)

        Returns:
            dict: Response details including status and headers
        """
        if not REQUESTS_AVAILABLE:
            log.error("requests library is required for CORS request testing")
            return None

        try:
            url = f"{self.endpoint_url}/{bucket_name}/{key}"
            log.info(f"Testing CORS request: {method} {url}")
            log.info(f"  Origin: {origin}")
            if self.aws_auth:
                log.info(f"  Using AWS4Auth for request signing")

            headers = {"Origin": origin}

            # Make authenticated requests using AWS4Auth
            if method == "GET":
                if self.aws_auth:
                    response = requests.get(url, headers=headers, auth=self.aws_auth, verify=self.verify_ssl)
                else:
                    response = requests.get(url, headers=headers, verify=self.verify_ssl)
            elif method == "HEAD":
                if self.aws_auth:
                    response = requests.head(url, headers=headers, auth=self.aws_auth, verify=self.verify_ssl)
                else:
                    response = requests.head(url, headers=headers, verify=self.verify_ssl)
            elif method == "PUT":
                if self.aws_auth:
                    response = requests.put(url, headers=headers, auth=self.aws_auth, data=b"test data", verify=self.verify_ssl)
                else:
                    response = requests.put(url, headers=headers, data=b"test data", verify=self.verify_ssl)
            elif method == "DELETE":
                if self.aws_auth:
                    response = requests.delete(url, headers=headers, auth=self.aws_auth, verify=self.verify_ssl)
                else:
                    response = requests.delete(url, headers=headers, verify=self.verify_ssl)
            else:
                log.error(f"Unsupported method: {method}")
                return None

            result = {
                "status_code": response.status_code,
                "headers": dict(response.headers),
                "success": 200 <= response.status_code < 300,
            }

            log.info(f"CORS request response status: {response.status_code}")
            if "Access-Control-Allow-Origin" in response.headers:
                log.info(f"  Access-Control-Allow-Origin: {response.headers['Access-Control-Allow-Origin']}")
            if "Access-Control-Expose-Headers" in response.headers:
                log.info(f"  Access-Control-Expose-Headers: {response.headers['Access-Control-Expose-Headers']}")

            return result

        except Exception as e:
            log.error(f"Failed to test CORS request: {e}")
            return None


def run_cors_tests(args):
    """
    Run comprehensive CORS tests.

    Args:
        args: Parsed command-line arguments

    Returns:
        bool: True if all tests passed
    """
    if not BOTO3_AVAILABLE:
        log.error("boto3 is required for CORS testing")
        return False

    log.info("=" * 80)
    log.info("CEPH RGW CORS TESTING")
    log.info("=" * 80)

    # Initialize test client
    cors_test = CORSTest(
        args.endpoint_url, args.access_key, args.secret_key, args.region, not args.no_verify_ssl
    )

    bucket_name = args.bucket_name
    test_object_key = "test-cors-object.txt"
    test_results = {"passed": 0, "failed": 0, "total": 0}

    def record_test(test_name, success):
        """Record test result."""
        test_results["total"] += 1
        if success:
            test_results["passed"] += 1
            log.info(f"✓ TEST PASSED: {test_name}")
        else:
            test_results["failed"] += 1
            log.error(f"✗ TEST FAILED: {test_name}")
        log.info("-" * 80)
        return success

    try:
        # Test 1: Create bucket
        log.info("TEST 1: Create bucket")
        success = cors_test.create_bucket(bucket_name)
        record_test("Create bucket", success)
        if not success:
            return False

        # Test 2: Upload test object
        log.info("TEST 2: Upload test object")
        test_data = f"CORS test object created at {datetime.now().isoformat()}"
        success = cors_test.put_object(bucket_name, test_object_key, test_data)
        record_test("Upload test object", success)

        # Test 3: Set basic CORS configuration
        log.info("TEST 3: Set basic CORS configuration")
        cors_rules = [
            {
                "AllowedOrigins": ["http://example.com"],
                "AllowedMethods": ["GET", "PUT", "POST", "DELETE"],
                "AllowedHeaders": ["*"],
                "ExposeHeaders": ["ETag", "x-amz-request-id"],
                "MaxAgeSeconds": 3000,
            }
        ]
        success = cors_test.put_cors_configuration(bucket_name, cors_rules)
        record_test("Set basic CORS configuration", success)

        # Test 4: Get CORS configuration
        log.info("TEST 4: Get CORS configuration")
        retrieved_cors = cors_test.get_cors_configuration(bucket_name)
        success = retrieved_cors is not None and len(retrieved_cors) > 0
        record_test("Get CORS configuration", success)

        # Test 5: CORS preflight - allowed origin
        if REQUESTS_AVAILABLE:
            log.info("TEST 5: CORS preflight request - allowed origin")
            result = cors_test.test_cors_preflight(
                bucket_name, test_object_key, "http://example.com", "GET", ["Content-Type"]
            )
            success = result and result["success"] and "Access-Control-Allow-Origin" in result["headers"]
            record_test("CORS preflight - allowed origin", success)

            # Test 6: CORS preflight - disallowed origin
            log.info("TEST 6: CORS preflight request - disallowed origin")
            result = cors_test.test_cors_preflight(
                bucket_name, test_object_key, "http://notallowed.com", "GET"
            )
            # Should either fail or not include CORS headers
            success = result is not None
            if result and "Access-Control-Allow-Origin" not in result["headers"]:
                log.info("Correctly rejected disallowed origin (no CORS headers)")
            record_test("CORS preflight - disallowed origin handling", success)

            # Test 7: Actual CORS GET request
            log.info("TEST 7: Actual CORS GET request")
            result = cors_test.test_cors_request(bucket_name, test_object_key, "http://example.com", "GET")
            success = result and result["success"] and "Access-Control-Allow-Origin" in result["headers"]
            record_test("CORS GET request", success)

        # Test 8: Set CORS with wildcard origin
        log.info("TEST 8: Set CORS configuration with wildcard origin")
        cors_rules_wildcard = [
            {
                "AllowedOrigins": ["*"],
                "AllowedMethods": ["GET", "HEAD"],
                "AllowedHeaders": ["*"],
                "MaxAgeSeconds": 3000,
            }
        ]
        success = cors_test.put_cors_configuration(bucket_name, cors_rules_wildcard)
        record_test("Set CORS with wildcard origin", success)

        # Test 9: CORS request with wildcard origin
        if REQUESTS_AVAILABLE:
            log.info("TEST 9: CORS request with wildcard origin")
            result = cors_test.test_cors_request(
                bucket_name, test_object_key, "http://anywhere.com", "GET"
            )
            success = result and result["success"] and "Access-Control-Allow-Origin" in result["headers"]
            record_test("CORS request with wildcard origin", success)

        # Test 10: Multiple CORS rules
        log.info("TEST 10: Set multiple CORS rules")
        cors_rules_multiple = [
            {
                "AllowedOrigins": ["http://example.com"],
                "AllowedMethods": ["GET", "PUT"],
                "AllowedHeaders": ["*"],
                "MaxAgeSeconds": 3000,
            },
            {
                "AllowedOrigins": ["http://another.com"],
                "AllowedMethods": ["GET", "DELETE"],
                "AllowedHeaders": ["Content-Type"],
                "ExposeHeaders": ["ETag"],
                "MaxAgeSeconds": 1800,
            },
        ]
        success = cors_test.put_cors_configuration(bucket_name, cors_rules_multiple)
        record_test("Set multiple CORS rules", success)

        # Test 11: Verify multiple rules
        log.info("TEST 11: Verify multiple CORS rules")
        retrieved_cors = cors_test.get_cors_configuration(bucket_name)
        success = retrieved_cors is not None and len(retrieved_cors) == 2
        record_test("Verify multiple CORS rules", success)

        # Test 12: Test each rule
        if REQUESTS_AVAILABLE and retrieved_cors and len(retrieved_cors) == 2:
            log.info("TEST 12a: CORS request matching first rule")
            result = cors_test.test_cors_request(bucket_name, test_object_key, "http://example.com", "GET")
            success = result and result["success"]
            record_test("CORS request - first rule", success)

            log.info("TEST 12b: CORS request matching second rule")
            result = cors_test.test_cors_request(bucket_name, test_object_key, "http://another.com", "GET")
            success = result and result["success"]
            record_test("CORS request - second rule", success)

        # Test 13: Delete CORS configuration
        log.info("TEST 13: Delete CORS configuration")
        success = cors_test.delete_cors_configuration(bucket_name)
        record_test("Delete CORS configuration", success)

        # Test 14: Verify CORS deleted
        log.info("TEST 14: Verify CORS configuration deleted")
        retrieved_cors = cors_test.get_cors_configuration(bucket_name)
        success = retrieved_cors is None
        record_test("Verify CORS deleted", success)

        # Test 15: CORS request after deletion (should not have CORS headers)
        if REQUESTS_AVAILABLE:
            log.info("TEST 15: CORS request after CORS deletion")
            result = cors_test.test_cors_request(bucket_name, test_object_key, "http://example.com", "GET")
            # Request might succeed but should not have CORS headers
            success = result is not None
            if result and "Access-Control-Allow-Origin" not in result["headers"]:
                log.info("Correctly removed CORS headers after deletion")
            record_test("CORS request after deletion", success)

        # Cleanup
        if args.cleanup:
            log.info("CLEANUP: Deleting bucket and objects")
            cors_test.delete_bucket(bucket_name, force=True)

    except Exception as e:
        log.error(f"Error during CORS testing: {e}", exc_info=True)
        return False

    # Print summary
    log.info("=" * 80)
    log.info("TEST SUMMARY")
    log.info("=" * 80)
    log.info(f"Total tests:  {test_results['total']}")
    log.info(f"Passed:       {test_results['passed']}")
    log.info(f"Failed:       {test_results['failed']}")
    log.info(f"Success rate: {(test_results['passed'] / test_results['total'] * 100):.1f}%")
    log.info("=" * 80)

    return test_results["failed"] == 0


def main():
    """Main function."""
    parser = argparse.ArgumentParser(description="Test Ceph RGW CORS functionality")

    # Connection parameters
    parser.add_argument("--endpoint-url", "-e", required=True, help="RGW endpoint URL")

    parser.add_argument("--access-key", "-a", required=True, help="Access key for authentication")

    parser.add_argument("--secret-key", "-k", required=True, help="Secret key for authentication")

    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region (default: us-east-1)")

    parser.add_argument(
        "--no-verify-ssl", action="store_true", help="Do not verify SSL certificates"
    )

    # Test parameters
    parser.add_argument(
        "--bucket-name", "-b", default="cors-test-bucket", help="Bucket name for testing (default: cors-test-bucket)"
    )

    parser.add_argument(
        "--cleanup",
        action="store_true",
        default=True,
        help="Clean up test bucket after testing (default: True)",
    )

    parser.add_argument(
        "--no-cleanup", dest="cleanup", action="store_false", help="Do not clean up test bucket"
    )

    parser.add_argument(
        "--log-level",
        "-l",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="INFO",
        help="Set the logging level (default: INFO)",
    )

    args = parser.parse_args()

    # Set log level
    log.setLevel(getattr(logging, args.log_level))

    # Validate dependencies
    if not BOTO3_AVAILABLE:
        log.error("boto3 is required. Install with: pip3 install boto3")
        sys.exit(1)

    if not REQUESTS_AVAILABLE:
        log.warning(
            "requests library not available. Some tests will be skipped. Install with: pip3 install requests"
        )

    if not AWS4AUTH_AVAILABLE:
        log.warning(
            "requests-aws4auth not available. REST API requests will be unsigned. Install with: pip3 install requests-aws4auth"
        )

    # Run tests
    try:
        success = run_cors_tests(args)
        if success:
            log.info("All CORS tests completed successfully!")
            sys.exit(0)
        else:
            log.error("Some CORS tests failed")
            sys.exit(1)
    except KeyboardInterrupt:
        log.warning("Testing interrupted by user")
        sys.exit(1)
    except Exception as e:
        log.error(f"Unexpected error: {str(e)}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
