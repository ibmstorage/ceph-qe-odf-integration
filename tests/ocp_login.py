#!/usr/bin/env python3
"""
Script to login to OpenShift Container Platform (OCP) cluster
using token authentication. Includes utilities to install OC CLI and AWS CLI.
"""

import argparse
import json
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import tarfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import oc_cmd

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)


def check_command_exists(command):
    """
    Check if a command exists in the system PATH.

    Args:
        command (str): Command name to check

    Returns:
        bool: True if command exists, False otherwise
    """
    try:
        subprocess.run(
            ["which", command],
            capture_output=True,
            check=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def install_oc_cli(install_dir="/usr/local/bin"):
    """
    Install OpenShift CLI (oc) utility.

    Args:
        install_dir (str): Directory to install the oc binary (default: /usr/local/bin)

    Returns:
        bool: True if installation successful, False otherwise
    """
    try:
        log.info("Installing OpenShift CLI (oc)...")

        system = platform.system().lower()
        machine = platform.machine().lower()

        if system == "linux":
            if "x86_64" in machine or "amd64" in machine:
                oc_url = "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/stable/openshift-client-linux.tar.gz"
            elif "aarch64" in machine or "arm64" in machine:
                oc_url = "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/stable/openshift-client-linux-arm64.tar.gz"
            else:
                log.error(f"Unsupported Linux architecture: {machine}")
                return False
        elif system == "darwin":
            if "arm64" in machine:
                oc_url = "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/stable/openshift-client-mac-arm64.tar.gz"
            else:
                oc_url = "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/stable/openshift-client-mac.tar.gz"
        else:
            log.error(f"Unsupported operating system: {system}")
            return False

        with tempfile.TemporaryDirectory() as tmpdir:
            archive_path = os.path.join(tmpdir, "oc.tar.gz")

            log.info(f"Downloading OC CLI from {oc_url}")
            download_cmd = ["curl", "-L", "-o", archive_path, oc_url]
            subprocess.run(download_cmd, check=True, capture_output=True)

            log.info("Extracting OC CLI...")
            with tarfile.open(archive_path, "r:gz") as tar:
                tar.extractall(tmpdir)

            oc_binary = os.path.join(tmpdir, "oc")
            kubectl_binary = os.path.join(tmpdir, "kubectl")

            if not os.path.exists(install_dir):
                log.info(f"Creating installation directory: {install_dir}")
                os.makedirs(install_dir, exist_ok=True)

            dest_oc = os.path.join(install_dir, "oc")
            dest_kubectl = os.path.join(install_dir, "kubectl")

            log.info(f"Installing oc binary to {dest_oc}")
            subprocess.run(["sudo", "mv", oc_binary, dest_oc], check=True)
            subprocess.run(["sudo", "chmod", "+x", dest_oc], check=True)

            if os.path.exists(kubectl_binary):
                log.info(f"Installing kubectl binary to {dest_kubectl}")
                subprocess.run(["sudo", "mv", kubectl_binary, dest_kubectl], check=True)
                subprocess.run(["sudo", "chmod", "+x", dest_kubectl], check=True)

        log.info("OpenShift CLI (oc) installed successfully")
        return True

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to install OC CLI: {e}")
        return False
    except Exception as e:
        log.error(f"Unexpected error during OC CLI installation: {str(e)}")
        return False


def install_awscli():
    """
    Install AWS CLI utility.

    Returns:
        bool: True if installation successful, False otherwise
    """
    try:
        log.info("Installing AWS CLI...")

        system = platform.system().lower()
        machine = platform.machine().lower()

        if system == "linux":
            if "x86_64" in machine or "amd64" in machine:
                aws_url = "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip"
            elif "aarch64" in machine or "arm64" in machine:
                aws_url = "https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip"
            else:
                log.error(f"Unsupported Linux architecture: {machine}")
                return False

            with tempfile.TemporaryDirectory() as tmpdir:
                archive_path = os.path.join(tmpdir, "awscliv2.zip")

                log.info(f"Downloading AWS CLI from {aws_url}")
                download_cmd = ["curl", "-L", "-o", archive_path, aws_url]
                subprocess.run(download_cmd, check=True, capture_output=True)

                log.info("Extracting AWS CLI...")
                with zipfile.ZipFile(archive_path, "r") as zip_ref:
                    zip_ref.extractall(tmpdir)

                install_script = os.path.join(tmpdir, "aws", "install")
                log.info("Running AWS CLI installer...")
                subprocess.run(["sudo", install_script], check=True)

        elif system == "darwin":
            log.info("Installing AWS CLI using pip3...")
            subprocess.run(
                ["pip3", "install", "--upgrade", "awscli"], check=True, capture_output=True
            )

        else:
            log.error(f"Unsupported operating system: {system}")
            return False

        log.info("AWS CLI installed successfully")
        return True

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to install AWS CLI: {e}")
        return False
    except Exception as e:
        log.error(f"Unexpected error during AWS CLI installation: {str(e)}")
        return False


def find_ceph_tools_pod(namespace=None):
    """
    Find the ceph-tools pod in the cluster.

    Args:
        namespace (str): Namespace to search in (default: search all namespaces)

    Returns:
        tuple: (pod_name, namespace) if found, (None, None) otherwise
    """
    try:
        log.info("Searching for ceph-tools pod...")

        if namespace:
            cmd = oc_cmd("get", "pods", "-n", namespace, "-o", "json")
        else:
            cmd = oc_cmd("get", "pods", "--all-namespaces", "-o", "json")

        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        pods_data = json.loads(result.stdout)

        for pod in pods_data.get("items", []):
            pod_name = pod["metadata"]["name"]
            pod_namespace = pod["metadata"]["namespace"]
            pod_status = pod["status"]["phase"]

            if "ceph-tools" in pod_name or "rook-ceph-tools" in pod_name:
                if pod_status == "Running":
                    log.info(f"Found ceph-tools pod: {pod_name} in namespace: {pod_namespace}")
                    return pod_name, pod_namespace
                else:
                    log.warning(f"Found ceph-tools pod {pod_name} but status is {pod_status}")

        log.error("No running ceph-tools pod found")
        return None, None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to search for ceph-tools pod: {e.stderr}")
        return None, None
    except Exception as e:
        log.error(f"Unexpected error while searching for ceph-tools pod: {str(e)}")
        return None, None


def create_rgw_user(pod_name, namespace, username, display_name=None, email=None):
    """
    Create a radosgw-admin user in the ceph-tools pod.

    Args:
        pod_name (str): Name of the ceph-tools pod
        namespace (str): Namespace of the pod
        username (str): Username for the RGW user
        display_name (str): Display name for the user
        email (str): Email for the user

    Returns:
        dict: User credentials with 'access_key' and 'secret_key', or None if failed
    """
    try:
        if not display_name:
            display_name = username

        log.info(f"Creating RGW user '{username}' in pod {pod_name}...")

        # Build the radosgw-admin command
        cmd_parts = [
            "radosgw-admin",
            "user",
            "create",
            f"--uid={username}",
            f"--display-name={display_name}"
        ]

        if email:
            cmd_parts.append(f"--email={email}")

        rgw_cmd = " ".join(cmd_parts)

        # Execute command in the pod
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)

        # Parse the JSON output to extract access key and secret key
        try:
            user_data = json.loads(result.stdout)
            keys = user_data.get("keys", [])

            if keys:
                access_key = keys[0].get("access_key")
                secret_key = keys[0].get("secret_key")

                if access_key and secret_key:
                    log.info(f"Successfully created RGW user '{username}'")
                    log.info(f"Access Key: {access_key}")
                    log.debug(f"Secret Key: {secret_key}")
                    return {
                        "access_key": access_key,
                        "secret_key": secret_key,
                        "user_id": username
                    }

        except json.JSONDecodeError:
            log.error("Failed to parse radosgw-admin output")
            log.debug(f"Output: {result.stdout}")

        return None

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to create RGW user: {e.stderr}")
        return None
    except subprocess.TimeoutExpired:
        log.error("Command timed out while creating RGW user")
        return None
    except Exception as e:
        log.error(f"Unexpected error while creating RGW user: {str(e)}")
        return None


def get_rgw_endpoint(pod_name, namespace):
    """
    Get the RGW service endpoint from the cluster.

    Args:
        pod_name (str): Name of the ceph-tools pod
        namespace (str): Namespace of the pod

    Returns:
        str: RGW endpoint URL, or None if not found
    """
    try:
        log.info("Getting RGW endpoint...")

        # Try to get the RGW service
        cmd = oc_cmd("get", "svc", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        svc_data = json.loads(result.stdout)

        for svc in svc_data.get("items", []):
            svc_name = svc["metadata"]["name"]

            if "rgw" in svc_name.lower():
                # Try to get the route first
                route_cmd = oc_cmd("get", "route", "-n", namespace, "-o", "json")
                route_result = subprocess.run(route_cmd, capture_output=True, text=True)

                if route_result.returncode == 0:
                    route_data = json.loads(route_result.stdout)
                    for route in route_data.get("items", []):
                        if "rgw" in route["metadata"]["name"].lower():
                            host = route["spec"].get("host")
                            tls = route["spec"].get("tls")
                            protocol = "https" if tls else "http"
                            endpoint = f"{protocol}://{host}"
                            log.info(f"Found RGW endpoint: {endpoint}")
                            return endpoint

                # If no route found, use service cluster IP
                cluster_ip = svc["spec"].get("clusterIP")
                ports = svc["spec"].get("ports", [])
                if cluster_ip and ports:
                    port = ports[0].get("port", 80)
                    endpoint = f"http://{cluster_ip}:{port}"
                    log.info(f"Found RGW endpoint (service): {endpoint}")
                    return endpoint

        log.warning("RGW endpoint not found, you may need to configure it manually")
        return None

    except Exception as e:
        log.error(f"Error getting RGW endpoint: {str(e)}")
        return None


def configure_awscli(access_key, secret_key, endpoint=None, profile="default", region="us-east-1"):
    """
    Configure AWS CLI with the provided credentials.

    Args:
        access_key (str): AWS/RGW access key
        secret_key (str): AWS/RGW secret key
        endpoint (str): Optional endpoint URL for RGW
        profile (str): AWS profile name (default: 'default')
        region (str): AWS region (default: 'us-east-1')

    Returns:
        bool: True if configuration successful, False otherwise
    """
    try:
        log.info(f"Configuring AWS CLI with profile '{profile}'...")

        # Configure access key
        subprocess.run(
            ["aws", "configure", "set", "aws_access_key_id", access_key, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure secret key
        subprocess.run(
            ["aws", "configure", "set", "aws_secret_access_key", secret_key, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure region
        subprocess.run(
            ["aws", "configure", "set", "region", region, "--profile", profile],
            check=True,
            capture_output=True
        )

        # Configure output format
        subprocess.run(
            ["aws", "configure", "set", "output", "json", "--profile", profile],
            check=True,
            capture_output=True
        )

        # If endpoint is provided, configure it
        if endpoint:
            # Create/update config file to include endpoint
            home_dir = os.path.expanduser("~")
            config_file = os.path.join(home_dir, ".aws", "config")

            os.makedirs(os.path.dirname(config_file), exist_ok=True)

            # Note: aws configure doesn't support setting endpoint directly
            # Users will need to use --endpoint-url flag or set it in config manually
            log.info(f"RGW Endpoint: {endpoint}")
            log.info(f"Use '--endpoint-url {endpoint}' flag with AWS CLI commands")

        log.info(f"AWS CLI configured successfully with profile '{profile}'")
        log.info(f"Access Key: {access_key}")
        log.info(f"Test with: aws s3 ls --profile {profile}" + (f" --endpoint-url {endpoint}" if endpoint else ""))

        return True

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to configure AWS CLI: {e}")
        return False
    except Exception as e:
        log.error(f"Unexpected error while configuring AWS CLI: {str(e)}")
        return False


def login_to_ocp(server_url, token, insecure=False):
    """
    Login to OCP cluster using token authentication.

    Args:
        server_url (str): OCP cluster server URL
        token (str): Authentication token
        insecure (bool): Skip TLS certificate verification

    Returns:
        bool: True if login successful, False otherwise
    """
    try:
        cmd = oc_cmd("login", server_url, "--token", token)

        if insecure:
            cmd.append("--insecure-skip-tls-verify=true")

        log.info(f"Attempting to login to OCP cluster: {server_url}")

        result = subprocess.run(
            cmd, capture_output=True, text=True, check=True, timeout=30
        )

        log.info("Successfully logged into OCP cluster")
        log.debug(f"Output: {result.stdout}")

        return True

    except subprocess.CalledProcessError as e:
        log.error(f"Failed to login to OCP cluster: {e.stderr}")
        return False
    except subprocess.TimeoutExpired:
        log.error("Login command timed out after 30 seconds")
        return False
    except FileNotFoundError:
        log.error("'oc' command not found. Please install OpenShift CLI tool")
        return False
    except Exception as e:
        log.error(f"Unexpected error during login: {str(e)}")
        return False


def main():
    """Main function to handle CLI arguments and execute login."""
    parser = argparse.ArgumentParser(
        description="Login to OpenShift Container Platform cluster using token authentication"
    )

    parser.add_argument(
        "--server",
        "-s",
        help="OCP cluster server URL (e.g., https://api.cluster.example.com:6443)",
    )

    parser.add_argument(
        "--token", "-t", help="Authentication token for OCP cluster"
    )

    parser.add_argument(
        "--insecure",
        "-k",
        action="store_true",
        help="Skip TLS certificate verification (not recommended for production)",
    )

    parser.add_argument(
        "--install-oc",
        action="store_true",
        help="Install OpenShift CLI (oc) utility",
    )

    parser.add_argument(
        "--install-awscli",
        action="store_true",
        help="Install AWS CLI utility",
    )

    parser.add_argument(
        "--install-all",
        action="store_true",
        help="Install both OC CLI and AWS CLI utilities",
    )

    parser.add_argument(
        "--install-dir",
        default="/usr/local/bin",
        help="Installation directory for binaries (default: /usr/local/bin)",
    )

    parser.add_argument(
        "--setup-rgw",
        action="store_true",
        help="Setup RGW user and configure AWS CLI (requires OCP login)",
    )

    parser.add_argument(
        "--rgw-user",
        default="rgw-admin-user",
        help="RGW username to create (default: rgw-admin-user)",
    )

    parser.add_argument(
        "--rgw-display-name",
        help="Display name for RGW user (default: same as username)",
    )

    parser.add_argument(
        "--rgw-email",
        help="Email for RGW user",
    )

    parser.add_argument(
        "--namespace",
        "-n",
        help="Namespace to search for ceph-tools pod (default: search all namespaces)",
    )

    parser.add_argument(
        "--aws-profile",
        default="default",
        help="AWS CLI profile name to configure (default: default)",
    )

    parser.add_argument(
        "--aws-region",
        default="us-east-1",
        help="AWS region for CLI configuration (default: us-east-1)",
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

    # Handle installations
    if args.install_all or args.install_oc or args.install_awscli:
        install_success = True

        if args.install_all or args.install_oc:
            if check_command_exists("oc"):
                log.info("OC CLI is already installed")
            else:
                if not install_oc_cli(args.install_dir):
                    install_success = False

        if args.install_all or args.install_awscli:
            if check_command_exists("aws"):
                log.info("AWS CLI is already installed")
            else:
                if not install_awscli():
                    install_success = False

        if install_success:
            log.info("All requested installations completed successfully")
            # If only installing, exit here
            if not args.server or not args.token:
                sys.exit(0)
        else:
            log.error("Some installations failed")
            sys.exit(1)

    # Validate required arguments for login
    if not args.server or not args.token:
        if not (args.install_all or args.install_oc or args.install_awscli):
            if args.setup_rgw:
                parser.error("--server and --token are required for OCP login when using --setup-rgw")
            else:
                parser.error("--server and --token are required for OCP login")
        else:
            # Installation only, no login required
            sys.exit(0)

    # Perform login
    success = login_to_ocp(args.server, args.token, args.insecure)

    if not success:
        log.error("OCP login failed")
        sys.exit(1)

    log.info("OCP login completed successfully")

    # Handle RGW setup if requested
    if args.setup_rgw:
        log.info("Starting RGW user setup and AWS CLI configuration...")

        # Find ceph-tools pod
        pod_name, pod_namespace = find_ceph_tools_pod(args.namespace)

        if not pod_name:
            log.error("Cannot proceed with RGW setup - ceph-tools pod not found")
            sys.exit(1)

        # Create RGW user
        credentials = create_rgw_user(
            pod_name,
            pod_namespace,
            args.rgw_user,
            args.rgw_display_name,
            args.rgw_email
        )

        if not credentials:
            log.error("Failed to create RGW user")
            sys.exit(1)

        # Get RGW endpoint
        endpoint = get_rgw_endpoint(pod_name, pod_namespace)

        # Check if AWS CLI is installed
        if not check_command_exists("aws"):
            log.error("AWS CLI is not installed. Install it with --install-awscli")
            sys.exit(1)

        # Configure AWS CLI
        config_success = configure_awscli(
            credentials["access_key"],
            credentials["secret_key"],
            endpoint,
            args.aws_profile,
            args.aws_region
        )

        if config_success:
            log.info("RGW setup and AWS CLI configuration completed successfully")
            sys.exit(0)
        else:
            log.error("AWS CLI configuration failed")
            sys.exit(1)

    # If we got here without --setup-rgw, just exit successfully after login
    sys.exit(0)


if __name__ == "__main__":
    main()
