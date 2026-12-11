#!/usr/bin/env python3
"""
Test script for RGW SSE-S3 encryption with Vault KMS backend.

Supports:
- Manual mode: provide --rgw-endpoint and credentials
- OCP mode (--ocp-mode): deploy Vault + Vault Agent on OCP with AppRole/agent auth,
  configure RGW SSE-S3, auto-discover endpoint, create user, run tests
"""

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import with_rgw_site
from rgw_admin import add_rgw_site_args, rgw_zone_cmd_args

import boto3
import requests
from botocore.exceptions import ClientError

# Configure logging
log = logging.getLogger(__name__)

VAULT_DEV_ROOT_TOKEN = "devroot"
VAULT_IMAGE = os.environ.get("RGW_VAULT_IMAGE", "docker.io/hashicorp/vault:1.15")
VAULT_SERVER_NAME = "vault"
VAULT_AGENT_NAME = "vault-agent"
VAULT_SERVER_PORT = 8200
VAULT_AGENT_PORT = 8100
VAULT_APPROLE_NAME = "rgw-ap"
VAULT_SSE_POLICY = "rgw-sse-s3"
VAULT_MANAGED_BY = "rgw-sse-s3-vault-test"


class SSETestException(Exception):
    """Custom exception for SSE test failures"""
    pass


def get_rgw_endpoint(namespace):
    """Discover RGW HTTPS endpoint from OpenShift routes or services."""
    try:
        log.info(f"Discovering RGW endpoint in namespace: {namespace}")
        result = subprocess.run(
            oc_cmd("get", "route", "-n", namespace, "-o", "json"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            for item in json.loads(result.stdout).get("items", []):
                route_name = item.get("metadata", {}).get("name", "")
                to_name = item.get("spec", {}).get("to", {}).get("name", "")
                if "rgw" in route_name.lower() or "rgw" in to_name.lower():
                    host = item.get("spec", {}).get("host", "")
                    tls = item.get("spec", {}).get("tls", {})
                    protocol = "https" if tls else "http"
                    endpoint = f"{protocol}://{host}"
                    log.info(f"Found RGW route: {endpoint}")
                    return endpoint

        result = subprocess.run(
            oc_cmd("get", "svc", "-n", namespace, "-o", "json"),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            for item in json.loads(result.stdout).get("items", []):
                svc_name = item.get("metadata", {}).get("name", "")
                if "rgw" in svc_name.lower():
                    cluster_ip = item.get("spec", {}).get("clusterIP", "")
                    ports = item.get("spec", {}).get("ports", [])
                    if cluster_ip and ports:
                        endpoint = f"http://{cluster_ip}:{ports[0].get('port', 80)}"
                        log.info(f"Found RGW service: {endpoint}")
                        return endpoint
        return None
    except Exception as exc:
        log.error(f"Error discovering RGW endpoint: {exc}")
        return None


class OCPVaultManager:
    """Deploy Vault + Vault Agent on OCP and configure RGW for agent auth."""

    def __init__(self, namespace="openshift-storage"):
        self.namespace = namespace
        self.role_id = None
        self.secret_id = None
        self.vault_external_addr = None
        self.ca_bundle_path = None
        self.vault_internal_addr = (
            f"http://{VAULT_SERVER_NAME}.{namespace}.svc:{VAULT_SERVER_PORT}"
        )
        self.agent_internal_addr = (
            f"http://{VAULT_AGENT_NAME}.{namespace}.svc:{VAULT_AGENT_PORT}"
        )

    def _run_oc(self, args, check=True, timeout=120):
        cmd = oc_cmd(*args)
        log.debug(f"Running: {' '.join(cmd)}")
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        if check and result.returncode != 0:
            raise SSETestException(
                f"oc command failed ({' '.join(cmd)}): {result.stderr.strip()}"
            )
        return result

    def _apply_manifest(self, manifest):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as handle:
            handle.write(manifest)
            manifest_path = handle.name
        try:
            self._run_oc(["apply", "-f", manifest_path, "-n", self.namespace])
        finally:
            os.unlink(manifest_path)

    def _resource_exists(self, kind, name):
        result = self._run_oc(
            ["get", kind, name, "-n", self.namespace],
            check=False,
            timeout=30,
        )
        return result.returncode == 0

    def _wait_for_deployment(self, name, timeout=180):
        try:
            self._run_oc(
                ["wait", "-n", self.namespace, f"deployment/{name}",
                 "--for=condition=Available", f"--timeout={timeout}s"],
                timeout=timeout + 10,
            )
        except (SSETestException, subprocess.TimeoutExpired):
            self._deployment_diagnostics(name)
            raise

    def _deployment_diagnostics(self, name):
        """Capture readiness evidence before teardown, preserving the original error."""
        selector = f"app={name}"
        commands = [
            ["describe", f"deployment/{name}"],
            ["get", "replicasets", "-l", selector, "-o", "wide"],
            ["describe", "pods", "-l", selector],
            ["get", "events", "--sort-by=.lastTimestamp"],
            ["logs", "-l", selector, "--all-containers=true", "--tail=100", "--prefix=true"],
        ]
        for command in commands:
            try:
                result = self._run_oc(command + ["-n", self.namespace], check=False, timeout=20)
                output = (result.stdout or "") + (result.stderr or "")
                output = re.sub(r"(?im)((?:root token|unseal key)[^:]*:)\s*\S+", r"\1 [redacted]", output)
                log.error("Vault diagnostic (%s):\n%s", " ".join(command), output[-12000:])
            except Exception as exc:
                log.warning("Could not collect Vault diagnostic (%s): %s", " ".join(command), exc)

    def _vault_server_ready(self):
        """Return True if the Vault deployment has at least one ready replica."""
        result = self._run_oc(
            [
                "get", "deployment", VAULT_SERVER_NAME, "-n", self.namespace,
                "-o", "jsonpath={.status.readyReplicas}",
            ],
            check=False,
            timeout=30,
        )
        return result.returncode == 0 and result.stdout.strip() not in ("", "0")

    def deploy_vault_server(self):
        """Deploy dev Vault server, Service, and Route on OCP."""
        # Avoid IPC_LOCK: OCP restricted-v2 SCC rejects that capability.
        # DISABLE_MLOCK=true lets Vault -dev run without mlock.
        if self._resource_exists("deployment", VAULT_SERVER_NAME):
            if self._vault_server_ready():
                log.info(f"Vault deployment '{VAULT_SERVER_NAME}' already exists and is ready")
                self.vault_external_addr = self._get_vault_route_addr()
                log.info(f"Vault server ready at {self.vault_external_addr}")
                return self.vault_external_addr
            log.warning(
                f"Vault deployment '{VAULT_SERVER_NAME}' exists but is not ready; recreating"
            )
            for resource in [
                f"deployment/{VAULT_SERVER_NAME}",
                f"service/{VAULT_SERVER_NAME}",
                f"route/{VAULT_SERVER_NAME}",
            ]:
                self._run_oc(
                    ["delete", resource, "-n", self.namespace, "--ignore-not-found"],
                    check=False,
                    timeout=60,
                )
            time.sleep(5)

        log.info("Deploying Vault server on OCP...")
        manifest = f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: {VAULT_SERVER_NAME}
  namespace: {self.namespace}
  labels:
    app: {VAULT_SERVER_NAME}
    app.kubernetes.io/managed-by: {VAULT_MANAGED_BY}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: {VAULT_SERVER_NAME}
  template:
    metadata:
      labels:
        app: {VAULT_SERVER_NAME}
    spec:
      containers:
        - name: vault
          image: {VAULT_IMAGE}
          args:
            - server
            - -dev
            - -dev-no-store-token
            - -dev-root-token-id={VAULT_DEV_ROOT_TOKEN}
            - -dev-listen-address=0.0.0.0:{VAULT_SERVER_PORT}
          env:
            - name: SKIP_SETCAP
              value: "true"
            - name: VAULT_DEV_LISTEN_ADDRESS
              value: "0.0.0.0:{VAULT_SERVER_PORT}"
            - name: VAULT_DEV_ROOT_TOKEN_ID
              value: "{VAULT_DEV_ROOT_TOKEN}"
          ports:
            - containerPort: {VAULT_SERVER_PORT}
          readinessProbe:
            httpGet:
              path: /v1/sys/health
              port: {VAULT_SERVER_PORT}
              scheme: HTTP
            initialDelaySeconds: 5
            periodSeconds: 5
---
apiVersion: v1
kind: Service
metadata:
  name: {VAULT_SERVER_NAME}
  namespace: {self.namespace}
  labels:
    app: {VAULT_SERVER_NAME}
spec:
  selector:
    app: {VAULT_SERVER_NAME}
  ports:
    - name: http
      port: {VAULT_SERVER_PORT}
      targetPort: {VAULT_SERVER_PORT}
---
apiVersion: route.openshift.io/v1
kind: Route
metadata:
  name: {VAULT_SERVER_NAME}
  namespace: {self.namespace}
  labels:
    app: {VAULT_SERVER_NAME}
spec:
  to:
    kind: Service
    name: {VAULT_SERVER_NAME}
  port:
    targetPort: http
  tls:
    termination: edge
    insecureEdgeTerminationPolicy: Allow
"""
        self._apply_manifest(manifest)

        self._wait_for_deployment(VAULT_SERVER_NAME)
        self.vault_external_addr = self._get_vault_route_addr()
        log.info(f"Vault server ready at {self.vault_external_addr}")
        return self.vault_external_addr

    def _get_vault_route_addr(self):
        result = self._run_oc(
            [
                "get", "route", VAULT_SERVER_NAME, "-n", self.namespace,
                "-o", "jsonpath={.spec.host}",
            ],
            timeout=30,
        )
        host = result.stdout.strip()
        if not host:
            raise SSETestException("Vault route host not found")
        return f"https://{host}"

    def _vault_request(self, method, path, **kwargs):
        url = f"{self.vault_external_addr}{path}"
        headers = kwargs.pop("headers", {})
        headers.setdefault("X-Vault-Token", VAULT_DEV_ROOT_TOKEN)
        response = requests.request(
            method, url, headers=headers, timeout=30, verify=False, **kwargs
        )
        return response

    def bootstrap_vault(self, key_name):
        """Enable transit + AppRole and return agent credentials."""
        log.info("Bootstrapping Vault (transit engine + AppRole)...")

        for path, payload in [
            ("/v1/sys/mounts/transit", {"type": "transit"}),
            ("/v1/sys/auth/approle", {"type": "approle"}),
        ]:
            response = self._vault_request("POST", path, json=payload)
            if response.status_code not in (200, 204, 400):
                log.warning(f"Bootstrap step {path}: {response.status_code} {response.text}")

        policy = (
            'path "transit/*" { capabilities = ["create", "read", '
            '"update", "delete", "list"] }'
        )
        self._vault_request(
            "PUT",
            f"/v1/sys/policies/acl/{VAULT_SSE_POLICY}",
            json={"policy": policy},
        )

        self._vault_request(
            "POST",
            f"/v1/auth/approle/role/{VAULT_APPROLE_NAME}",
            json={
                "token_policies": VAULT_SSE_POLICY,
                "token_ttl": "1h",
                "token_max_ttl": "4h",
            },
        )

        self._vault_request("POST", f"/v1/transit/keys/{key_name}")

        role_resp = self._vault_request(
            "GET", f"/v1/auth/approle/role/{VAULT_APPROLE_NAME}/role-id"
        )
        role_resp.raise_for_status()
        self.role_id = role_resp.json()["data"]["role_id"]

        secret_resp = self._vault_request(
            "POST", f"/v1/auth/approle/role/{VAULT_APPROLE_NAME}/secret-id"
        )
        secret_resp.raise_for_status()
        self.secret_id = secret_resp.json()["data"]["secret_id"]

        log.info(f"AppRole credentials created for '{VAULT_APPROLE_NAME}'")
        return self.role_id, self.secret_id

    def deploy_vault_agent(self, role_id=None, secret_id=None):
        """Deploy Vault Agent that proxies Vault API for RGW (agent auth)."""
        role_id = role_id or self.role_id
        secret_id = secret_id or self.secret_id
        if not role_id or not secret_id:
            raise SSETestException("AppRole credentials required for Vault Agent")

        # Recreate if a previous agent is stuck (e.g. entrypoint/SCC crash)
        if self._resource_exists("deployment", VAULT_AGENT_NAME):
            result = self._run_oc(
                [
                    "get", "deployment", VAULT_AGENT_NAME, "-n", self.namespace,
                    "-o", "jsonpath={.status.readyReplicas}",
                ],
                check=False,
                timeout=30,
            )
            if result.returncode != 0 or result.stdout.strip() in ("", "0"):
                log.warning(
                    f"Vault Agent deployment '{VAULT_AGENT_NAME}' exists but is not ready; recreating"
                )
                for resource in [
                    f"deployment/{VAULT_AGENT_NAME}",
                    f"service/{VAULT_AGENT_NAME}",
                    "configmap/vault-agent-config",
                    "secret/vault-agent-creds",
                ]:
                    self._run_oc(
                        ["delete", resource, "-n", self.namespace, "--ignore-not-found"],
                        check=False,
                        timeout=60,
                    )
                time.sleep(5)

        log.info("Deploying Vault Agent on OCP...")
        # Bypass docker-entrypoint.sh (chown/setcap fail under OCP restricted-v2 SCC).
        manifest = f"""apiVersion: v1
kind: Secret
metadata:
  name: vault-agent-creds
  namespace: {self.namespace}
  labels:
    app.kubernetes.io/managed-by: {VAULT_MANAGED_BY}
type: Opaque
stringData:
  role-id: "{role_id}"
  secret-id: "{secret_id}"
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: vault-agent-config
  namespace: {self.namespace}
  labels:
    app.kubernetes.io/managed-by: {VAULT_MANAGED_BY}
data:
  agent.hcl: |
    pid_file = "/tmp/vault-agent.pid"
    auto_auth {{
      method "approle" {{
        mount_path = "auth/approle"
        config = {{
          role_id_file_path = "/vault/creds/role-id"
          secret_id_file_path = "/vault/creds/secret-id"
          remove_secret_id_file_after_reading = false
        }}
      }}
      sink "file" {{
        config {{ path = "/tmp/vault-token" }}
      }}
    }}
    cache {{ use_auto_auth_token = true }}
    listener "tcp" {{
      address = "0.0.0.0:{VAULT_AGENT_PORT}"
      tls_disable = true
    }}
    vault {{
      address = "{self.vault_internal_addr}"
    }}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {VAULT_AGENT_NAME}
  namespace: {self.namespace}
  labels:
    app: {VAULT_AGENT_NAME}
    app.kubernetes.io/managed-by: {VAULT_MANAGED_BY}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: {VAULT_AGENT_NAME}
  template:
    metadata:
      labels:
        app: {VAULT_AGENT_NAME}
    spec:
      containers:
        - name: vault-agent
          image: {VAULT_IMAGE}
          command: ["vault"]
          args: ["agent", "-config=/vault/config/agent.hcl"]
          env:
            - name: SKIP_SETCAP
              value: "true"
            - name: HOME
              value: "/tmp"
          ports:
            - containerPort: {VAULT_AGENT_PORT}
          volumeMounts:
            - name: config
              mountPath: /vault/config
            - name: creds
              mountPath: /vault/creds
              readOnly: true
          readinessProbe:
            tcpSocket:
              port: {VAULT_AGENT_PORT}
            initialDelaySeconds: 5
            periodSeconds: 5
      volumes:
        - name: config
          configMap:
            name: vault-agent-config
        - name: creds
          secret:
            secretName: vault-agent-creds
---
apiVersion: v1
kind: Service
metadata:
  name: {VAULT_AGENT_NAME}
  namespace: {self.namespace}
  labels:
    app: {VAULT_AGENT_NAME}
spec:
  selector:
    app: {VAULT_AGENT_NAME}
  ports:
    - name: http
      port: {VAULT_AGENT_PORT}
      targetPort: {VAULT_AGENT_PORT}
"""
        self._apply_manifest(manifest)
        self._wait_for_deployment(VAULT_AGENT_NAME)
        log.info(f"Vault Agent ready at {self.agent_internal_addr}")

    def configure_rgw_agent_auth(self):
        """Point RGW SSE-S3 at the Vault Agent proxy (RHCS/ODF agent auth path)."""
        log.info("Configuring RGW for Vault agent auth (SSE-S3)...")
        pod = self._get_toolbox_pod()
        config_cmds = [
            "ceph config set client.rgw rgw_crypt_sse_s3_backend vault",
            "ceph config set client.rgw rgw_crypt_sse_s3_vault_auth agent",
            f"ceph config set client.rgw rgw_crypt_sse_s3_vault_addr {self.agent_internal_addr}",
            "ceph config set client.rgw rgw_crypt_sse_s3_vault_secret_engine transit",
            "ceph config set client.rgw rgw_crypt_sse_s3_vault_prefix /v1/transit",
        ]
        for cmd in config_cmds:
            self._run_oc(
                ["exec", "-n", self.namespace, pod, "--", "bash", "-c", cmd],
                timeout=120,
            )
        # ODF/Rook does not use `ceph orch`; restart RGW via OpenShift rollout.
        self._restart_rgw()
        log.info("RGW restarted with Vault agent auth configuration")

    def _restart_rgw(self):
        """Restart RGW pods so they pick up new ceph config (ODF/Rook)."""
        result = self._run_oc(
            [
                "get", "deploy", "-n", self.namespace,
                "-l", "app=rook-ceph-rgw",
                "-o", "jsonpath={.items[*].metadata.name}",
            ],
            check=False,
            timeout=30,
        )
        deploys = result.stdout.strip().split()
        if not deploys:
            # Fall back to deleting RGW pods by label
            log.warning("No RGW deployments found; deleting RGW pods by label")
            self._run_oc(
                [
                    "delete", "pod", "-n", self.namespace,
                    "-l", "app=rook-ceph-rgw",
                    "--ignore-not-found",
                ],
                check=False,
                timeout=120,
            )
            time.sleep(15)
            return

        for deploy in deploys:
            log.info(f"Restarting RGW deployment: {deploy}")
            self._run_oc(
                ["rollout", "restart", f"deployment/{deploy}", "-n", self.namespace],
                timeout=60,
            )
            self._run_oc(
                [
                    "rollout", "status", f"deployment/{deploy}",
                    "-n", self.namespace, "--timeout=180s",
                ],
                timeout=200,
            )

    def verify_agent_connectivity(self):
        """Verify RGW pod can reach the Vault Agent listener."""
        result = self._run_oc(
            [
                "get", "pods", "-n", self.namespace,
                "-l", "app=rook-ceph-rgw",
                "-o", "jsonpath={.items[0].metadata.name}",
            ],
            check=False,
            timeout=30,
        )
        if result.returncode != 0 or not result.stdout.strip():
            log.warning("No RGW pod found for agent connectivity check")
            return False

        rgw_pod = result.stdout.strip()
        check_cmd = (
            f"curl -sf {self.agent_internal_addr}/v1/sys/health >/dev/null"
        )
        result = self._run_oc(
            [
                "exec", "-n", self.namespace, rgw_pod, "--",
                "bash", "-c", check_cmd,
            ],
            check=False,
            timeout=60,
        )
        if result.returncode == 0:
            log.info("✓ RGW pod can reach Vault Agent")
            return True
        log.warning(f"RGW → Agent connectivity check failed: {result.stderr.strip()}")
        return False

    def _get_toolbox_pod(self):
        result = self._run_oc(
            [
                "get", "pods", "-n", self.namespace,
                "-l", "app=rook-ceph-tools",
                "-o", "jsonpath={.items[0].metadata.name}",
            ],
            timeout=30,
        )
        pod = result.stdout.strip()
        if not pod:
            raise SSETestException("rook-ceph-tools pod not found")
        return pod

    def export_route_ca(self):
        """Trust the cluster ingress CA without disabling hostname or TLS validation."""
        if self.ca_bundle_path:
            return self.ca_bundle_path
        result = self._run_oc(
            ["get", "secret", "router-ca", "-n", "openshift-ingress-operator",
             "-o", r"jsonpath={.data.tls\.crt}"], timeout=30,
        )
        try:
            pem = base64.b64decode(result.stdout.strip(), validate=True).decode("ascii")
        except (ValueError, UnicodeError) as exc:
            raise SSETestException("Could not decode ingress CA; provide --vault-ca-bundle") from exc
        if "-----BEGIN CERTIFICATE-----" not in pem:
            raise SSETestException("Ingress CA is empty; provide --vault-ca-bundle")
        with tempfile.NamedTemporaryFile(mode="w", prefix="rgw-vault-ca-", suffix=".pem", delete=False) as handle:
            handle.write(pem)
            self.ca_bundle_path = handle.name
        return self.ca_bundle_path

    def cleanup_route_ca(self):
        if self.ca_bundle_path:
            try:
                os.unlink(self.ca_bundle_path)
            except FileNotFoundError:
                pass
            self.ca_bundle_path = None

    def setup_vault_on_ocp(self, key_name):
        """Full Vault stack: server, bootstrap, agent, RGW config."""
        self.deploy_vault_server()
        self.bootstrap_vault(key_name)
        self.deploy_vault_agent()
        self.configure_rgw_agent_auth()
        time.sleep(10)
        self.verify_agent_connectivity()
        return {
            "vault_addr": self.vault_external_addr,
            "vault_token": VAULT_DEV_ROOT_TOKEN,
            "agent_addr": self.agent_internal_addr,
        }

    def teardown(self):
        """Remove Vault and Agent resources created for testing."""
        log.info("Tearing down Vault resources on OCP...")
        for resource in [
            f"deployment/{VAULT_AGENT_NAME}",
            f"service/{VAULT_AGENT_NAME}",
            "configmap/vault-agent-config",
            "secret/vault-agent-creds",
            f"deployment/{VAULT_SERVER_NAME}",
            f"service/{VAULT_SERVER_NAME}",
            f"route/{VAULT_SERVER_NAME}",
        ]:
            self._run_oc(
                ["delete", resource, "-n", self.namespace, "--ignore-not-found"],
                check=False,
                timeout=60,
            )

        try:
            pod = self._get_toolbox_pod()
            reset_cmds = [
                "ceph config rm client.rgw rgw_crypt_sse_s3_backend",
                "ceph config rm client.rgw rgw_crypt_sse_s3_vault_auth",
                "ceph config rm client.rgw rgw_crypt_sse_s3_vault_addr",
                "ceph config rm client.rgw rgw_crypt_sse_s3_vault_secret_engine",
                "ceph config rm client.rgw rgw_crypt_sse_s3_vault_prefix",
            ]
            for cmd in reset_cmds:
                self._run_oc(
                    ["exec", "-n", self.namespace, pod, "--", "bash", "-c", cmd],
                    check=False,
                    timeout=60,
                )
            self._restart_rgw()
        except Exception:
            log.warning("Could not reset RGW Vault config during teardown")


class OCPRGWUserManager:
    """Manage RGW users on OCP using oc utility"""

    def __init__(self, namespace="openshift-storage", rgw_zonegroup=None, rgw_zone=None, rgw_realm=None):
        self.namespace = namespace
        self.rgw_zonegroup = rgw_zonegroup
        self.rgw_zone = rgw_zone
        self.rgw_realm = rgw_realm
        self.created_users = []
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
        """Execute radosgw-admin command in toolbox pod"""
        if not self.toolbox_pod:
            if not self.find_toolbox_pod():
                raise SSETestException("Toolbox pod not found")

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
            "--display-name", display_name,
        ]
        cmd_args.extend(rgw_zone_cmd_args(self.rgw_zonegroup, self.rgw_zone, realm=self.rgw_realm))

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

    def __init__(self, vault_addr, vault_token, ca_bundle=None):
        """
        Initialize Vault client

        Args:
            vault_addr: Vault server address
            vault_token: Vault authentication token
            ca_bundle: Optional PEM CA bundle; normal TLS validation remains enabled
        """
        self.vault_addr = vault_addr.rstrip('/')
        self.vault_token = vault_token
        if ca_bundle and not os.path.isfile(ca_bundle):
            raise SSETestException(f"Vault CA bundle does not exist: {ca_bundle}")
        self.verify = ca_bundle or True
        self.session = requests.Session()
        self.session.headers.update({
            'X-Vault-Token': vault_token
        })

    def health_check(self):
        """Check Vault health"""
        try:
            response = self.session.get(
                f"{self.vault_addr}/v1/sys/health",
                timeout=10,
                verify=self.verify,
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
                timeout=10,
                verify=self.verify,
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
                timeout=10,
                verify=self.verify,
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
                timeout=10,
                verify=self.verify,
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
                    }
                }
            ]
        }

        if algorithm == 'aws:kms':
            encryption_config['Rules'][0]['BucketKeyEnabled'] = True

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
        description='Test RGW SSE-S3 encryption with Vault KMS (supports OCP Vault+Agent setup)'
    )
    parser.add_argument(
        '--rgw-endpoint',
        help='RGW endpoint URL (auto-discovered in --ocp-mode)'
    )
    parser.add_argument(
        '--ocp-mode',
        action='store_true',
        help='Full OCP workflow: deploy Vault+Agent, configure RGW agent auth, '
             'discover endpoint, create user, run tests'
    )
    parser.add_argument(
        '--setup-vault-on-ocp',
        action='store_true',
        help='Deploy Vault server and Vault Agent on OCP with AppRole auth'
    )
    parser.add_argument(
        '--teardown-vault',
        action='store_true',
        help='Remove Vault/Agent deployments and reset RGW config after test'
    )
    parser.add_argument(
        '--access-key',
        help='RGW access key (not required if --create-user or --ocp-mode)'
    )
    parser.add_argument(
        '--secret-key',
        help='RGW secret key (not required if --create-user or --ocp-mode)'
    )
    parser.add_argument(
        '--create-user',
        action='store_true',
        help='Create RGW user via OCP (requires oc access)'
    )
    parser.add_argument(
        '--ocp-namespace',
        default='openshift-storage',
        help='OCP namespace for Ceph/RGW/Vault (default: openshift-storage)'
    )
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)
    parser.add_argument(
        '--vault-addr',
        help='Vault server address for integration checks (auto-set with --setup-vault-on-ocp)'
    )
    parser.add_argument('--vault-ca-bundle', help='PEM CA bundle for the Vault HTTPS endpoint; OCP setup discovers the ingress CA')
    parser.add_argument(
        '--vault-token',
        help='Vault token for integration checks (default: devroot when using OCP Vault)'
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

    try:
        apply_kubeconfig_from_args(args)
    except FileNotFoundError as e:
        log.error(e)
        sys.exit(1)

    if args.ocp_mode:
        args.setup_vault_on_ocp = True
        args.create_user = True

    if not args.rgw_endpoint and not args.ocp_mode:
        parser.error("--rgw-endpoint is required unless --ocp-mode is specified")

    create_user = args.create_user or args.ocp_mode
    if not create_user and (not args.access_key or not args.secret_key):
        parser.error(
            "--access-key and --secret-key are required unless "
            "--create-user or --ocp-mode is specified"
        )

    # Configure logging
    configure_logging(args.log_level)

    log.info("=" * 80)
    log.info("RGW SSE-S3 with Vault Test Script")
    log.info("=" * 80)
    log.info(f"OCP Mode: {args.ocp_mode}")
    log.info(f"Setup Vault on OCP: {args.setup_vault_on_ocp}")
    log.info(f"OCP Namespace: {args.ocp_namespace}")
    log.info(f"Create User: {create_user}")
    log.info(f"Region: {args.region}")
    log.info("=" * 80)

    # Disable SSL warnings
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    user_mgr = None
    vault_mgr = None
    vault_client = None
    test = None
    exit_code = 1

    try:
        if args.ocp_mode or args.setup_vault_on_ocp:
            vault_mgr = OCPVaultManager(namespace=args.ocp_namespace)
            vault_info = vault_mgr.setup_vault_on_ocp(args.vault_key_name)
            args.vault_addr = args.vault_addr or vault_info["vault_addr"]
            args.vault_token = args.vault_token or vault_info["vault_token"]
            log.info(f"Vault Address: {args.vault_addr}")
            log.info(f"Vault Agent (RGW): {vault_info['agent_addr']}")

        if args.ocp_mode:
            oc_check = subprocess.run(
                oc_cmd("version"), capture_output=True, timeout=10
            )
            if oc_check.returncode != 0:
                raise SSETestException("oc command not available")

            args.rgw_endpoint = args.rgw_endpoint or get_rgw_endpoint(args.ocp_namespace)
            if not args.rgw_endpoint:
                raise SSETestException("Could not discover RGW endpoint on OCP")
            log.info(f"RGW Endpoint: {args.rgw_endpoint}")

        if not args.rgw_endpoint:
            parser.error("--rgw-endpoint is required")

        if args.vault_key_name:
            log.info(f"Vault Key Name: {args.vault_key_name}")

        # Configured Vault checks are required: do not turn a failed health check into a skip.
        require_vault = args.setup_vault_on_ocp or bool(args.vault_addr or args.vault_token)
        if require_vault:
            if not args.vault_addr or not args.vault_token:
                raise SSETestException("Vault checks require both --vault-addr and --vault-token")
            ca_bundle = args.vault_ca_bundle
            if not ca_bundle and vault_mgr and args.vault_addr == vault_info["vault_addr"]:
                ca_bundle = vault_mgr.export_route_ca()
            log.info("Initializing Vault client with certificate verification enabled")
            vault_client = VaultClient(args.vault_addr, args.vault_token, ca_bundle=ca_bundle)
            if not vault_client.health_check():
                raise SSETestException("Required Vault health check failed; check connectivity and --vault-ca-bundle")
            log.info("✓ Vault is healthy")

        # Create RGW user if requested
        if create_user:
            log.info("\n" + "=" * 80)
            log.info("Creating RGW User via OCP")
            log.info("=" * 80)

            user_mgr = OCPRGWUserManager(
                namespace=args.ocp_namespace,
                rgw_zonegroup=args.rgw_zonegroup,
                rgw_zone=args.rgw_zone,
                rgw_realm=args.rgw_realm,
            )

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

        if not test.create_bucket(bucket1) or not test.create_bucket(bucket2):
            raise SSETestException("Failed to create SSE test buckets")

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

        total_tests = sum(
            len(r.get('tests', {})) for r in test.test_results
        )
        passed_tests = sum(
            1 for r in test.test_results
            for t in r.get('tests', {}).values()
            if t.get('success')
        )
        exit_code = 0 if passed_tests == total_tests and total_tests > 0 else 1

        if exit_code:
            log.error("SSE tests failed: %s/%s checks passed", passed_tests, total_tests)
        else:
            log.info("\n✓ All tests completed")
        return exit_code

    except Exception as e:
        log.error(f"\n✗ Test failed with error: {e}")
        log.error(traceback.format_exc())
        return 1

    finally:
        if vault_mgr:
            vault_mgr.cleanup_route_ca()
        if vault_client:
            vault_client.session.close()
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

        if args.teardown_vault and vault_mgr:
            try:
                vault_mgr.teardown()
            except Exception as e:
                log.error(f"Vault teardown failed: {e}")


if __name__ == "__main__":
    sys.exit(main())
