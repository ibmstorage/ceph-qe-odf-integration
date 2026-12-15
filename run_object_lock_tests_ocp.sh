#!/bin/bash
#
# Wrapper script to run Object Lock / WORM tests on OCP RGW endpoint
#
# This script simplifies running Object Lock tests on OpenShift by
# automatically discovering the RGW endpoint and creating test users.
#

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OBJECT_LOCK_SCRIPT="${SCRIPT_DIR}/test_rgw_object_lock.py"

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

Run RGW Object Lock / WORM tests on OCP cluster.

Optional:
  --namespace NS        OCP namespace (default: auto-discover)
  --endpoint-url URL    RGW endpoint URL (default: auto-discover)
  --rgw-user USER       RGW user ID to create (default: auto-generate)
  --bucket-name NAME    Bucket name (default: object-lock-test-bucket)
  --no-cleanup          Do not clean up resources after testing
  --log-level LEVEL     Log level: DEBUG, INFO, WARNING, ERROR (default: INFO)
  --help                Show this help message

Examples:
  # Basic usage (auto-discover everything)
  $0

  # Specify namespace
  $0 --namespace openshift-storage

  # Custom configuration with no cleanup
  $0 --namespace openshift-storage \\
     --bucket-name worm-test-bucket \\
     --no-cleanup

  # Debug mode
  $0 --log-level DEBUG

EOF
    exit 1
}

# Default values
NAMESPACE=""
ENDPOINT_URL=""
RGW_USER=""
BUCKET_NAME="object-lock-test-bucket"
CLEANUP="--cleanup"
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
        CLEANUP="--no-cleanup"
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
    log_error "Or use: ./utility/ocp_login.py --server <server> --token <token>"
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
log_info "Object Lock / WORM Test Configuration:"
log_info "  Namespace:      ${NAMESPACE:-auto-discover}"
log_info "  Endpoint:       ${ENDPOINT_URL:-auto-discover}"
log_info "  RGW User:       ${RGW_USER:-auto-generate}"
log_info "  Bucket:         $BUCKET_NAME"
log_info "  Cleanup:        ${CLEANUP/--/}"
log_info "  Log Level:      $LOG_LEVEL"
echo ""

# Build command
CMD="python3 $OBJECT_LOCK_SCRIPT --ocp-mode --create-user"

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
CMD="$CMD $CLEANUP"
CMD="$CMD --log-level $LOG_LEVEL"

# Run the script
log_info "Starting Object Lock / WORM tests..."
echo ""

eval "$CMD"

EXIT_CODE=$?

echo ""
if [[ $EXIT_CODE -eq 0 ]]; then
    log_info "✓ Object Lock / WORM tests completed successfully!"
else
    log_error "✗ Object Lock / WORM tests failed with exit code: $EXIT_CODE"
fi

exit $EXIT_CODE
