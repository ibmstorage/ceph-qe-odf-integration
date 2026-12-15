#!/bin/bash
#
# Wrapper script to run RGW account operations on OCP/ODF
#
# Creates RGW account, root user, regular users, buckets, and performs
# object operations using AWS CLI.
#

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACCOUNT_OPS_SCRIPT="${SCRIPT_DIR}/rgw_account_operations.py"

# Color output
GREEN='\033[0;32m'
RED='\033[0;31m'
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

usage() {
    cat <<EOF
Usage: $0 [OPTIONS]

Run RGW account operations on OCP/ODF cluster using AWS CLI.

This script performs the following operations:
  1. Creates RGW root account
  2. Creates root user on the account
  3. Creates regular users
  4. Creates buckets
  5. Uploads objects
  6. Lists buckets and objects
  7. Downloads objects

Optional:
  --namespace NS        OCP namespace (default: auto-discover)
  --endpoint-url URL    RGW endpoint URL (default: auto-discover)
  --account-name NAME   RGW account name (default: auto-generate)
  --root-user USER      Root user ID (default: auto-generate)
  --num-users N         Number of regular users to create (default: 10)
  --num-buckets N       Number of buckets to create (default: 10)
  --num-objects N       Number of objects to upload/download (default: 10)
  --user-prefix PREFIX  Prefix for user IDs (default: testuser)
  --bucket-prefix PFX   Prefix for bucket names (default: test-bucket-)
  --object-prefix PFX   Prefix for object names (default: test-object-)
  --save-credentials F  Save credentials to JSON file
  --download-dir DIR    Directory to download objects to
  --log-level LEVEL     Log level: DEBUG, INFO, WARNING, ERROR (default: INFO)
  --help                Show this help message

Examples:
  # Basic usage (auto-discover everything)
  $0

  # Specify namespace
  $0 --namespace openshift-storage

  # Custom configuration
  $0 --namespace openshift-storage \\
     --account-name my-account \\
     --num-users 20 \\
     --num-buckets 15 \\
     --num-objects 50

  # Save credentials and debug
  $0 --save-credentials /tmp/rgw-creds.json --log-level DEBUG

EOF
    exit 1
}

# Default values
NAMESPACE=""
ENDPOINT_URL=""
ACCOUNT_NAME=""
ROOT_USER=""
NUM_USERS="10"
NUM_BUCKETS="10"
NUM_OBJECTS="10"
USER_PREFIX="testuser"
BUCKET_PREFIX="test-bucket-"
OBJECT_PREFIX="test-object-"
SAVE_CREDENTIALS=""
DOWNLOAD_DIR=""
LOG_LEVEL="INFO"

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
    --namespace)
        NAMESPACE="$2"
        shift 2
        ;;
    --endpoint-url)
        ENDPOINT_URL="$2"
        shift 2
        ;;
    --account-name)
        ACCOUNT_NAME="$2"
        shift 2
        ;;
    --root-user)
        ROOT_USER="$2"
        shift 2
        ;;
    --num-users)
        NUM_USERS="$2"
        shift 2
        ;;
    --num-buckets)
        NUM_BUCKETS="$2"
        shift 2
        ;;
    --num-objects)
        NUM_OBJECTS="$2"
        shift 2
        ;;
    --user-prefix)
        USER_PREFIX="$2"
        shift 2
        ;;
    --bucket-prefix)
        BUCKET_PREFIX="$2"
        shift 2
        ;;
    --object-prefix)
        OBJECT_PREFIX="$2"
        shift 2
        ;;
    --save-credentials)
        SAVE_CREDENTIALS="$2"
        shift 2
        ;;
    --download-dir)
        DOWNLOAD_DIR="$2"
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

# Check prerequisites
log_info "Checking prerequisites..."

if ! command -v python3 &>/dev/null; then
    log_error "python3 is required but not installed"
    exit 1
fi

if ! command -v oc &>/dev/null; then
    log_error "oc (OpenShift CLI) is required but not installed"
    log_error "Install with: ./utility/ocp_login.py --install-oc"
    exit 1
fi

if ! command -v aws &>/dev/null; then
    log_error "aws (AWS CLI) is required but not installed"
    log_error "Install with: pip3 install awscli"
    exit 1
fi

# Check if logged into OCP
if ! oc whoami &>/dev/null; then
    log_error "Not logged into OpenShift cluster"
    log_error "Please login first with: oc login <server> --token <token>"
    exit 1
fi

log_info "✓ Logged into OCP cluster as: $(oc whoami)"

# Display configuration
log_info "RGW Account Operations Configuration:"
log_info "  Namespace:       ${NAMESPACE:-auto-discover}"
log_info "  Endpoint:        ${ENDPOINT_URL:-auto-discover}"
log_info "  Account Name:    ${ACCOUNT_NAME:-auto-generate}"
log_info "  Root User:       ${ROOT_USER:-auto-generate}"
log_info "  Regular Users:   $NUM_USERS"
log_info "  Buckets:         $NUM_BUCKETS"
log_info "  Objects:         $NUM_OBJECTS"
log_info "  Log Level:       $LOG_LEVEL"
echo ""

# Build command
CMD="python3 $ACCOUNT_OPS_SCRIPT"

if [[ -n "$NAMESPACE" ]]; then
    CMD="$CMD --namespace $NAMESPACE"
fi

if [[ -n "$ENDPOINT_URL" ]]; then
    CMD="$CMD --endpoint-url $ENDPOINT_URL"
fi

if [[ -n "$ACCOUNT_NAME" ]]; then
    CMD="$CMD --account-name $ACCOUNT_NAME"
fi

if [[ -n "$ROOT_USER" ]]; then
    CMD="$CMD --root-user $ROOT_USER"
fi

CMD="$CMD --num-users $NUM_USERS"
CMD="$CMD --num-buckets $NUM_BUCKETS"
CMD="$CMD --num-objects $NUM_OBJECTS"
CMD="$CMD --user-prefix $USER_PREFIX"
CMD="$CMD --bucket-prefix $BUCKET_PREFIX"
CMD="$CMD --object-prefix $OBJECT_PREFIX"

if [[ -n "$SAVE_CREDENTIALS" ]]; then
    CMD="$CMD --save-credentials $SAVE_CREDENTIALS"
fi

if [[ -n "$DOWNLOAD_DIR" ]]; then
    CMD="$CMD --download-dir $DOWNLOAD_DIR"
fi

CMD="$CMD --log-level $LOG_LEVEL"

# Run the script
log_info "Starting RGW account operations..."
echo ""

eval "$CMD"

EXIT_CODE=$?

echo ""
if [[ $EXIT_CODE -eq 0 ]]; then
    log_info "✓ RGW account operations completed successfully!"
else
    log_error "✗ RGW account operations failed with exit code: $EXIT_CODE"
fi

exit $EXIT_CODE
