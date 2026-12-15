# RGW Setup and Testing Utilities

This directory contains utilities for setting up and testing RGW (RADOS Gateway) on OpenShift Container Platform (OCP) clusters.

## Scripts Overview

### 1. `ocp_login.py`
Complete OCP login and RGW setup automation.

**Features:**
- Install OC CLI and AWS CLI utilities
- Login to OCP cluster with token authentication
- Find ceph-tools pod automatically
- Create RGW admin user via radosgw-admin
- Configure AWS CLI with RGW credentials

### 2. `rgw_operations.py`
Comprehensive RGW operations and testing script.

**Features:**
- Create multiple RGW users
- Create multiple S3 buckets
- Upload/download objects
- List buckets and objects
- Supports both AWS CLI and boto3

### 3. `setup_and_test_rgw.sh`
End-to-end orchestration script combining both utilities.

## Prerequisites

- Python 3.6+
- Access to an OCP cluster with Ceph/RGW deployed
- OCP authentication token
- (Optional) boto3 library: `pip3 install boto3`

## Quick Start

### Complete Workflow (Recommended)

```bash
# Run the complete workflow
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <your-ocp-token> \
  --install-tools
```

This will:
1. Install OC and AWS CLI
2. Login to OCP
3. Setup RGW admin user
4. Configure AWS CLI
5. Create 10 users
6. Create 10 buckets
7. Upload 10 objects
8. Download 10 objects
9. List all buckets and objects

### Step-by-Step Workflow

#### Step 1: Install Tools (if needed)

```bash
./utility/ocp_login.py --install-all
```

#### Step 2: Login to OCP and Setup RGW

```bash
./utility/ocp_login.py \
  --server https://api.cluster.example.com:6443 \
  --token <your-token> \
  --setup-rgw \
  --aws-profile rgw-test
```

This creates an RGW admin user and configures AWS CLI with the credentials.

#### Step 3: Run RGW Operations

```bash
# Get the RGW endpoint from Step 2 output
RGW_ENDPOINT="https://rgw.apps.cluster.example.com"

# Get pod info
POD_NAME=$(oc get pods -n openshift-storage -o json | \
  python3 -c "import sys,json; \
  pods=[p for p in json.load(sys.stdin)['items'] if 'ceph-tools' in p['metadata']['name']]; \
  print(pods[0]['metadata']['name'] if pods else '')")

# Run operations
./utility/rgw_operations.py \
  --endpoint-url $RGW_ENDPOINT \
  --profile rgw-test \
  --pod-name $POD_NAME \
  --namespace openshift-storage \
  --create-users 10 \
  --create-buckets 10 \
  --upload-objects 10 \
  --download-objects 10
```

## Detailed Usage

### ocp_login.py Options

```bash
# Install tools only
./utility/ocp_login.py --install-oc
./utility/ocp_login.py --install-awscli
./utility/ocp_login.py --install-all

# Login only
./utility/ocp_login.py \
  --server https://api.cluster.example.com:6443 \
  --token <token>

# Login + RGW setup
./utility/ocp_login.py \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --setup-rgw \
  --namespace openshift-storage \
  --rgw-user my-admin-user \
  --aws-profile my-profile

# Skip SSL verification (for test environments)
./utility/ocp_login.py \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --insecure \
  --setup-rgw
```

### rgw_operations.py Options

```bash
# Using AWS CLI (default)
./utility/rgw_operations.py \
  --endpoint-url https://rgw.apps.cluster.example.com \
  --profile rgw-test \
  --create-buckets 5 \
  --upload-objects 20

# Using boto3 (requires access key and secret)
./utility/rgw_operations.py \
  --endpoint-url https://rgw.apps.cluster.example.com \
  --access-key <access-key> \
  --secret-key <secret-key> \
  --use-boto3 \
  --create-buckets 5 \
  --upload-objects 20

# Create users (requires pod access)
./utility/rgw_operations.py \
  --endpoint-url https://rgw.apps.cluster.example.com \
  --profile rgw-test \
  --pod-name rook-ceph-tools-xxx \
  --namespace openshift-storage \
  --create-users 20 \
  --user-prefix myuser \
  --save-credentials users.json

# Skip user creation, only bucket operations
./utility/rgw_operations.py \
  --endpoint-url https://rgw.apps.cluster.example.com \
  --profile rgw-test \
  --create-users 0 \
  --create-buckets 10 \
  --upload-objects 50

# Custom download directory
./utility/rgw_operations.py \
  --endpoint-url https://rgw.apps.cluster.example.com \
  --profile rgw-test \
  --upload-objects 10 \
  --download-objects 10 \
  --download-dir ./my-downloads

# No SSL verification
./utility/rgw_operations.py \
  --endpoint-url http://rgw.cluster.local \
  --profile rgw-test \
  --no-verify-ssl \
  --create-buckets 5
```

### setup_and_test_rgw.sh Options

```bash
# Basic usage
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <token>

# With tools installation
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --install-tools

# Specify namespace
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --namespace openshift-storage

# Custom test parameters
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --create-users 20 \
  --create-buckets 5 \
  --upload-objects 50 \
  --aws-profile my-test-profile

# Debug mode
./utility/setup_and_test_rgw.sh \
  --server https://api.cluster.example.com:6443 \
  --token <token> \
  --log-level DEBUG
```

## Manual AWS CLI Usage

After setup, you can use AWS CLI directly:

```bash
# List buckets
aws s3 ls \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com

# Create bucket
aws s3 mb s3://my-test-bucket \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com

# Upload file
aws s3 cp myfile.txt s3://my-test-bucket/ \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com

# Download file
aws s3 cp s3://my-test-bucket/myfile.txt ./downloaded.txt \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com

# List objects
aws s3 ls s3://my-test-bucket/ \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com

# Sync directory
aws s3 sync ./local-dir s3://my-test-bucket/ \
  --profile rgw-test \
  --endpoint-url https://rgw.apps.cluster.example.com
```

## Using boto3 in Python Scripts

```python
import boto3
from botocore.client import Config

# Create S3 client
s3 = boto3.client(
    's3',
    endpoint_url='https://rgw.apps.cluster.example.com',
    aws_access_key_id='<access-key>',
    aws_secret_access_key='<secret-key>',
    config=Config(signature_version='s3v4')
)

# List buckets
response = s3.list_buckets()
for bucket in response['Buckets']:
    print(bucket['Name'])

# Create bucket
s3.create_bucket(Bucket='my-bucket')

# Upload object
s3.put_object(
    Bucket='my-bucket',
    Key='myfile.txt',
    Body=b'Hello World'
)

# Download object
response = s3.get_object(Bucket='my-bucket', Key='myfile.txt')
data = response['Body'].read()
```

## Troubleshooting

### OC CLI not found
```bash
./utility/ocp_login.py --install-oc
```

### AWS CLI not found
```bash
./utility/ocp_login.py --install-awscli
```

### Cannot find ceph-tools pod
```bash
# List all pods
oc get pods --all-namespaces | grep ceph

# Specify namespace explicitly
./utility/ocp_login.py --server <url> --token <token> \
  --setup-rgw --namespace openshift-storage
```

### SSL Certificate errors
```bash
# For OCP login
./utility/ocp_login.py --server <url> --token <token> --insecure

# For RGW operations
./utility/rgw_operations.py --endpoint-url <url> --no-verify-ssl
```

### User creation fails
Ensure you have the correct pod name and namespace:
```bash
# Find ceph-tools pod
oc get pods --all-namespaces | grep ceph-tools

# Use the correct namespace
./utility/rgw_operations.py \
  --endpoint-url <url> \
  --pod-name <pod-name> \
  --namespace <namespace> \
  --create-users 10
```

## Output Examples

### Successful Workflow
```
[INFO] Starting RGW Setup and Testing Workflow
[INFO] Step 1: Installing OC and AWS CLI tools...
[INFO] Step 2: Logging into OCP cluster and setting up RGW admin user...
[INFO] Successfully logged into OCP cluster
[INFO] Found ceph-tools pod: rook-ceph-tools-xxx in namespace: openshift-storage
[INFO] Creating RGW user 'rgw-admin-user'...
[INFO] Successfully created RGW user 'rgw-admin-user'
[INFO] Access Key: ABCD1234EXAMPLE
[INFO] RGW Endpoint: https://rgw.apps.cluster.example.com
[INFO] AWS CLI configured successfully
[INFO] Step 3: Creating 10 RGW users...
[INFO] Created 10 users successfully
[INFO] Step 4: Creating 10 buckets...
[INFO] Created 10 buckets successfully
[INFO] Step 5: Uploading 10 objects...
[INFO] Uploaded 10 objects successfully
[INFO] Step 6: Downloading 10 objects...
[INFO] Downloaded 10 objects successfully

WORKFLOW SUMMARY
================
Users created:      10
Buckets created:    10
Objects uploaded:   10
Objects downloaded: 10
```

## Integration with Existing Tests

These utilities can be integrated with existing RGW v2 tests:

```python
import subprocess
import json

# Setup RGW environment
subprocess.run([
    'python3', 'utility/ocp_login.py',
    '--server', ocp_server,
    '--token', ocp_token,
    '--setup-rgw'
])

# Run operations
subprocess.run([
    'python3', 'utility/rgw_operations.py',
    '--endpoint-url', rgw_endpoint,
    '--profile', 'default',
    '--create-users', '50',
    '--create-buckets', '20',
    '--upload-objects', '100'
])
```

## Notes

- User credentials created via radosgw-admin are saved to JSON when using `--save-credentials`
- Downloaded objects are saved to a temporary directory by default
- Bucket names include random suffixes to avoid conflicts
- All operations are logged with timestamps
- Scripts support both AWS CLI and boto3 for maximum flexibility
- SSL verification can be disabled for development/test environments

## Support

For issues or questions:
- Check the troubleshooting section above
- Review logs with `--log-level DEBUG`
- Ensure OCP cluster has RGW deployed and running
- Verify network connectivity to RGW endpoint
