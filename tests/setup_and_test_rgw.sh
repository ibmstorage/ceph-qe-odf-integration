#!/bin/bash
#
# Complete RGW Setup and Testing Workflow
#
# This script orchestrates the complete workflow:
# 1. Install OC and AWS CLI tools
# 2. Login to OCP cluster
# 3. Setup RGW admin user and configure AWS CLI
# 4. Create users, buckets, and perform object operations
#
# Usage:
#   ./setup_and_test_rgw.sh --server <ocp-server-url> --token <ocp-token>
#

set -e

# Default values
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OCP_LOGIN_SCRIPT="${SCRIPT_DIR}/ocp_login.py"
RGW_OPS_SCRIPT="${SCRIPT_DIR}/rgw_operations.py"
LOG_LEVEL="INFO"
INSTALL_TOOLS=false
NAMESPACE=""
AWS_PROFILE="rgw-test"

# Color output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

# Parse arguments
usage() {
    cat <<EOF
Usage: $0 [OPTIONS]

Complete RGW setup and testing workflow for OCP.

Required:
  --server URL          OCP cluster server URL
  --token TOKEN         OCP authentication token

Optional:
  --namespace NS        Namespace to search for ceph-tools pod (default: search all)
  --install-tools       Install OC and AWS CLI if not present
  --aws-profile NAME    AWS CLI profile name (default: rgw-test)
  --insecure           Skip TLS verification for OCP login
  --create-users N      Number of users to create (default: 10)
  --create-buckets N    Number of buckets to create (default: 10)
  --upload-objects N    Number of objects to upload (default: 10)
  --log-level LEVEL     Logging level: DEBUG, INFO, WARNING, ERROR (default: INFO)
  --help               Show this help message

Examples:
  # Basic usage
  $0 --server https://api.cluster.example.com:6443 --token <token>

  # With tools installation
  $0 --server https://api.cluster.example.com:6443 --token <token> --install-tools

  # Specify namespace
  $0 --server https://api.cluster.example.com:6443 --token <token> --namespace openshift-storage

  # Custom test parameters
  $0 --server https://api.cluster.example.com:6443 --token <token> \\
     --create-users 20 --create-buckets 5 --upload-objects 50

EOF
    exit 1
}

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
    --server)
        OCP_SERVER="$2"
        shift 2
        ;;
    --token)
        OCP_TOKEN="$2"
        shift 2
        ;;
    --namespace)
        NAMESPACE="$2"
        shift 2
        ;;
    --install-tools)
        INSTALL_TOOLS=true
        shift
        ;;
    --aws-profile)
        AWS_PROFILE="$2"
        shift 2
        ;;
    --insecure)
        INSECURE="--insecure"
        shift
        ;;
    --create-users)
        CREATE_USERS="$2"
        shift 2
        ;;
    --create-buckets)
        CREATE_BUCKETS="$2"
        shift 2
        ;;
    --upload-objects)
        UPLOAD_OBJECTS="$2"
        shift 2
        ;;
    --log-level)
        LOG_LEVEL="$2"
        shift 2
        ;;
    --help)
        usage
        ;;
    *)
        log_error "Unknown option: $1"
        usage
        ;;
    esac
done

# Validate required parameters
if [[ -z "$OCP_SERVER" || -z "$OCP_TOKEN" ]]; then
    log_error "Missing required parameters: --server and --token"
    usage
fi

log_info "Starting RGW Setup and Testing Workflow"
log_info "========================================"

# Step 1: Install tools if requested
if [[ "$INSTALL_TOOLS" == true ]]; then
    log_info "Step 1: Installing OC and AWS CLI tools..."
    python3 "$OCP_LOGIN_SCRIPT" --install-all --log-level "$LOG_LEVEL"
else
    log_info "Step 1: Skipping tool installation (use --install-tools to install)"
fi

# Step 2: Login to OCP and setup RGW
log_info "Step 2: Logging into OCP cluster and setting up RGW admin user..."
SETUP_ARGS="--server $OCP_SERVER --token $OCP_TOKEN --setup-rgw --aws-profile $AWS_PROFILE --log-level $LOG_LEVEL"
if [[ -n "$NAMESPACE" ]]; then
    SETUP_ARGS="$SETUP_ARGS --namespace $NAMESPACE"
fi
if [[ -n "$INSECURE" ]]; then
    SETUP_ARGS="$SETUP_ARGS $INSECURE"
fi

python3 "$OCP_LOGIN_SCRIPT" $SETUP_ARGS

# Extract endpoint URL and credentials from AWS config
log_info "Step 3: Retrieving RGW endpoint and credentials..."
ENDPOINT_URL=$(python3 -c "
import subprocess
import json
result = subprocess.run(['oc', 'get', 'route', '-n', '$NAMESPACE', '-o', 'json'],
                       capture_output=True, text=True)
if result.returncode == 0:
    routes = json.loads(result.stdout)
    for route in routes.get('items', []):
        if 'rgw' in route['metadata']['name'].lower():
            host = route['spec'].get('host')
            tls = route['spec'].get('tls')
            protocol = 'https' if tls else 'http'
            print(f'{protocol}://{host}')
            break
" 2>/dev/null)

if [[ -z "$ENDPOINT_URL" ]]; then
    # Try to get from service
    log_warn "Could not determine RGW endpoint from routes, please provide manually"
    read -p "Enter RGW endpoint URL: " ENDPOINT_URL
fi

log_info "RGW Endpoint: $ENDPOINT_URL"

# Step 4: Find ceph-tools pod for user creation
log_info "Step 4: Finding ceph-tools pod..."
FIND_POD_CMD="oc get pods --all-namespaces -o json"
if [[ -n "$NAMESPACE" ]]; then
    FIND_POD_CMD="oc get pods -n $NAMESPACE -o json"
fi

POD_INFO=$(eval "$FIND_POD_CMD" | python3 -c "
import sys
import json
data = json.load(sys.stdin)
for pod in data.get('items', []):
    name = pod['metadata']['name']
    ns = pod['metadata']['namespace']
    status = pod['status']['phase']
    if ('ceph-tools' in name or 'rook-ceph-tools' in name) and status == 'Running':
        print(f'{name}:{ns}')
        break
" 2>/dev/null)

if [[ -z "$POD_INFO" ]]; then
    log_error "Could not find running ceph-tools pod"
    exit 1
fi

POD_NAME="${POD_INFO%%:*}"
POD_NAMESPACE="${POD_INFO##*:}"
log_info "Found pod: $POD_NAME in namespace: $POD_NAMESPACE"

# Step 5: Run RGW operations
log_info "Step 5: Performing RGW operations..."
RGW_OPS_ARGS="--endpoint-url $ENDPOINT_URL --profile $AWS_PROFILE --log-level $LOG_LEVEL"
RGW_OPS_ARGS="$RGW_OPS_ARGS --pod-name $POD_NAME --namespace $POD_NAMESPACE"

if [[ -n "$CREATE_USERS" ]]; then
    RGW_OPS_ARGS="$RGW_OPS_ARGS --create-users $CREATE_USERS"
fi
if [[ -n "$CREATE_BUCKETS" ]]; then
    RGW_OPS_ARGS="$RGW_OPS_ARGS --create-buckets $CREATE_BUCKETS"
fi
if [[ -n "$UPLOAD_OBJECTS" ]]; then
    RGW_OPS_ARGS="$RGW_OPS_ARGS --upload-objects $UPLOAD_OBJECTS"
fi

python3 "$RGW_OPS_SCRIPT" $RGW_OPS_ARGS

# Step 6: Success
log_info "========================================"
log_info "RGW Setup and Testing completed successfully!"
log_info ""
log_info "You can now use AWS CLI with:"
log_info "  aws s3 ls --profile $AWS_PROFILE --endpoint-url $ENDPOINT_URL"
log_info ""
log_info "Or run individual operations:"
log_info "  python3 $RGW_OPS_SCRIPT --endpoint-url $ENDPOINT_URL --profile $AWS_PROFILE [options]"
