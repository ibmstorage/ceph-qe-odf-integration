# ceph-odf-integration

This repo contains scripts to login to OCP and perform RGW operations against the RGW endpoint on an ODF ceph cluster(internal).

Ocp_login.py

New Features:

  1. Install OC CLI - Downloads and installs the latest stable OpenShift CLI
    - Auto-detects OS (Linux/macOS) and architecture (x86_64/ARM64)
    - Installs both oc and kubectl binaries
    - Supports custom installation directory
  2. Install AWS CLI - Installs AWS CLI utility
    - Linux: Downloads official AWS CLI v2 installer
    - macOS: Uses pip3 for installation
    - Architecture-aware (x86_64/ARM64)
  3. Smart Installation - Checks if tools already exist before installing
  4. Find Ceph Tools Pod
    - Automatically searches for ceph-tools or rook-ceph-tools pod
    - Supports searching in specific namespace or all namespaces
    - Validates pod is in Running state

  5. Create RGW User
    - Uses oc rsh to execute radosgw-admin user create in ceph-tools pod
    - Parses JSON output to extract access key and secret key
    - Supports custom display name and email

  6. Get RGW Endpoint
    - Automatically discovers RGW service endpoint
    - Checks for routes (with HTTPS/HTTP detection)
    - Falls back to service ClusterIP if route not found

Usage Examples:

 Complete workflow: Install tools, login, setup RGW, and configure AWS CLI
  ./utility/ocp_login.py \
    --install-all \
    --server https://api.cluster.example.com:6443 \
    --token <your-token> \
    --setup-rgw

 Setup RGW with custom user and namespace
  ./utility/ocp_login.py \
    -s https://api.cluster.example.com:6443 \
    -t <token> \
    --setup-rgw \
    --rgw-user my-test-user \
    --rgw-email test@example.com \
    --namespace openshift-storage

  # Workflow:

  1. Login to OCP cluster with token
  2. Search for ceph-tools pod (across all namespaces or specific one)
  3. Execute radosgw-admin user create via oc rsh
  4. Extract access key and secret key from JSON output
  5. Discover RGW endpoint (route or service)
  6. Configure AWS CLI with credentials and profile
  7. Display test command with endpoint URL

  Output Example:

  After successful execution, you'll see:
  Access Key: ABCD1234EXAMPLE
  RGW Endpoint: https://rgw.apps.cluster.example.com
  Test with: aws s3 ls --profile default --endpoint-url https://rgw.apps.cluster.example.com


