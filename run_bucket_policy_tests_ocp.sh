#!/bin/bash
#
# Wrapper script to run RGW bucket policy tests on OCP/ODF
#
# Tests various bucket policy scenarios including:
# - Public read/write access
# - Cross-user access (non-owner operations)
# - Allow all users to get objects
# - Deny delete operations
# - Prefix-based access control
# - List bucket access
# - Multiple policy statements
#

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLICY_SCRIPT="${SCRIPT_DIR}/test_rgw_bucket_policy.py"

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

Run RGW bucket policy tests on OCP/ODF cluster.

Tests include:
  1. Public read access (anonymous users can read)
  2. Public write access (anonymous users can write)
  3. Cross-user put/delete (non-owner operations)
  4. Allow all authenticated users to get objects
  5. Deny delete operations
  6. Prefix-based access control
  7. List bucket access
  8. Multiple policy statements
  9. Delete bucket policy

Optional:
  --namespace NS        OCP namespace (default: auto-discover)
  --endpoint-url URL    RGW endpoint URL (default: auto-discover)
  --rgw-user USER       Primary RGW user ID (default: auto-generate)
  --bucket-name NAME    Test bucket name (default: bucket-policy-test)
  --no-cleanup          Do not cleanup test resources after completion
  --log-level LEVEL     Log level: DEBUG, INFO, WARNING, ERROR (default: INFO)
  --help                Show this help message

Examples:
  # Basic usage (auto-discover everything, create users)
  $0

  # Specify namespace
  $0 --namespace openshift-storage

  # Keep test resources for inspection
  $0 --no-cleanup --log-level DEBUG

  # Custom bucket name
  $0 --bucket-name my-policy-tests

EOF
    exit 1
}

# Default values
NAMESPACE=""
ENDPOINT_URL=""
RGW_USER=""
BUCKET_NAME="bucket-policy-test"
CLEANUP="true"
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
    --rgw-user)
        RGW_USER="$2"
        shift 2
        ;;
    --bucket-name)
        BUCKET_NAME="$2"
        shift 2
        ;;
    --no-cleanup)
        CLEANUP="false"
        shift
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

# Check if logged into OCP
if ! oc whoami &>/dev/null; then
    log_error "Not logged into OpenShift cluster"
    log_error "Please login first with: oc login <server> --token <token>"
    exit 1
fi

log_info "✓ Logged into OCP cluster as: $(oc whoami)"

# Check boto3
if ! python3 -c "import boto3" 2>/dev/null; then
    log_warn "boto3 is not installed"
    log_warn "Installing boto3..."
    pip3 install boto3 || {
        log_error "Failed to install boto3"
        exit 1
    }
fi

# Display configuration
log_info "RGW Bucket Policy Test Configuration:"
log_info "  Namespace:    ${NAMESPACE:-auto-discover}"
log_info "  Endpoint:     ${ENDPOINT_URL:-auto-discover}"
log_info "  RGW User:     ${RGW_USER:-auto-generate (2 users)}"
log_info "  Bucket:       $BUCKET_NAME"
log_info "  Cleanup:      $CLEANUP"
log_info "  Log Level:    $LOG_LEVEL"
echo ""

# Build command
CMD="python3 $POLICY_SCRIPT --ocp-mode --create-user"

if [[ -n "$NAMESPACE" ]]; then
    CMD="$CMD --namespace $NAMESPACE"
fi

if [[ -n "$ENDPOINT_URL" ]]; then
    CMD="$CMD --endpoint-url $ENDPOINT_URL"
fi

if [[ -n "$RGW_USER" ]]; then
    CMD="$CMD --rgw-user $RGW_USER"
fi

CMD="$CMD --bucket-name $BUCKET_NAME"

if [[ "$CLEANUP" == "false" ]]; then
    CMD="$CMD --no-cleanup"
fi

CMD="$CMD --log-level $LOG_LEVEL"

# Run the script
log_info "Starting RGW bucket policy tests..."
echo ""

eval "$CMD"

EXIT_CODE=$?

echo ""
if [[ $EXIT_CODE -eq 0 ]]; then
    log_info "✓ RGW bucket policy tests completed successfully!"
else
    log_error "✗ RGW bucket policy tests failed with exit code: $EXIT_CODE"
fi

exit $EXIT_CODE
