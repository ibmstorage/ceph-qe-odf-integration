#!/usr/bin/env python3
"""
Test script for RGW STS AssumeRole and AssumeRoleWithWebIdentity operations
Tests various role permissions and validates S3 operations with assumed credentials
Supports creating RGW users on OCP using oc utility
"""

import argparse
import base64
import hashlib
import secrets
import requests

from oc_utils import oc_cmd
import json
import logging
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime

# Configure logging
log = logging.getLogger(__name__)


class Keycloak:
    def __init__(self, client_id="sts_client", client_secret=None, ip_addr="localhost",
                 attributes=None, namespace=None):
        self.client_id = client_id
        self.client_secret = client_secret or secrets.token_hex(24)
        self.ip_addr = ip_addr
        self.namespace = namespace
        self.resource_name = None
        self.base_url = f"http://{ip_addr}:8180"
        self.admin_password = secrets.token_hex(24) if namespace else "admin"
        self.access_token = None
        try:
            if namespace:
                self._install_ocp()
            else:
                running = self._run(["podman", "ps", "--filter", "name=^keycloak$", "--format", "{{.Names}}"],
                                    capture_output=True, text=True, timeout=10)
                if "keycloak" not in running.stdout.splitlines():
                    self.install_keycloak()
            self._wait_ready()
            self.access_token = self.get_initial_web_access_token()
            self.update_realm_token_lifespan()
            self.create_client()
            self.add_service_account_roles_to_client(client_name=self.client_id)
            self.set_audience_in_token(self.client_id, "set_audience_scope", "set_audience_mapper")
            self.set_session_tags_in_token(self.client_id)
            username = f"service-account-{self.client_id}"
            if attributes is None:
                self.remove_user_attributes(username=username)
            else:
                self.set_user_attributes(attributes=attributes, username=username)
            self.token = self.get_web_access_token()
            self.issuer_url = self.base_url + "/realms/master"
        except Exception:
            self.close()
            raise

    def _run(self, command, **kwargs):
        if kwargs.get("shell"):
            # Preserve failures from curl when legacy commands pipe through jq.
            command = "set -o pipefail; " + command
            kwargs["executable"] = "/bin/bash"
        result = subprocess.run(command, **kwargs)
        if result.returncode != 0:
            error = result.stderr or "no stderr"
            for secret in (self.access_token, self.client_secret, self.admin_password):
                if secret:
                    error = error.replace(secret, "[redacted]")
            raise RuntimeError(f"Keycloak command failed (exit {result.returncode}): {error[-2000:]}")
        return result

    @staticmethod
    def _json_output(result):
        try:
            return json.loads(result.stdout)
        except (ValueError, TypeError) as exc:
            raise RuntimeError("Keycloak returned empty or invalid JSON") from exc

    def _request_json(self, method, path, **kwargs):
        response = requests.request(method, self.base_url + path, timeout=10, **kwargs)
        if not response.ok:
            raise RuntimeError(f"Keycloak HTTP {response.status_code} for {path}")
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError(f"Keycloak returned invalid JSON for {path}") from exc

    def _wait_ready(self, timeout=180):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                config = self._request_json("GET", "/realms/master/.well-known/openid-configuration")
                if config.get("issuer") and config.get("jwks_uri"):
                    return
                last_error = "OIDC discovery document is incomplete"
            except (requests.RequestException, RuntimeError) as exc:
                last_error = str(exc)
            time.sleep(2)
        raise RuntimeError(f"Keycloak did not become ready within {timeout}s: {last_error}")

    def _install_ocp(self):
        self.resource_name = "interop-keycloak-" + secrets.token_hex(4)
        name = self.resource_name
        labels = {"app": name}
        resources = {"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "labels": labels},
             "spec": {"selector": labels, "ports": [{"name": "http", "port": 8080, "targetPort": 8080}]}},
            {"apiVersion": "route.openshift.io/v1", "kind": "Route", "metadata": {"name": name, "labels": labels},
             "spec": {"to": {"kind": "Service", "name": name}, "port": {"targetPort": "http"}}},
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "labels": labels},
             "spec": {"replicas": 1, "selector": {"matchLabels": labels}, "template": {
                 "metadata": {"labels": labels}, "spec": {"containers": [{
                     "name": "keycloak", "image": os.environ.get("RGW_KEYCLOAK_IMAGE", "quay.io/keycloak/keycloak:22.0.0"),
                     "args": ["start-dev", "--http-port=8080", "--hostname-strict=false"],
                     "env": [{"name": "KEYCLOAK_ADMIN", "value": "admin"},
                             {"name": "KEYCLOAK_ADMIN_PASSWORD", "value": self.admin_password}],
                     "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
                                         "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
                     "readinessProbe": {"httpGet": {"path": "/realms/master", "port": 8080},
                                        "initialDelaySeconds": 5, "periodSeconds": 5},
                     "volumeMounts": [{"name": "data", "mountPath": "/opt/keycloak/data"}],
                 }], "volumes": [{"name": "data", "emptyDir": {}}]}}}},
        ]}
        self._run(oc_cmd("apply", "-n", self.namespace, "-f", "-"), input=json.dumps(resources),
                  capture_output=True, text=True, timeout=60)
        result = self._run(oc_cmd("get", "route", name, "-n", self.namespace, "-o", "jsonpath={.spec.host}"),
                           capture_output=True, text=True, timeout=30)
        host = result.stdout.strip()
        if not host:
            raise RuntimeError("Keycloak route has no host")
        self.base_url = "http://" + host
        self._run(oc_cmd("set", "env", f"deployment/{name}", "-n", self.namespace,
                         "KC_HOSTNAME_URL=" + self.base_url), capture_output=True, text=True, timeout=30)
        self._run(oc_cmd("rollout", "status", f"deployment/{name}", "-n", self.namespace, "--timeout=180s"),
                  capture_output=True, text=True, timeout=190)

    def get_token(self):
        self.token = self.get_web_access_token()
        return self.token

    def get_thumbprints(self):
        jwks = self._request_json("GET", "/realms/master/protocol/openid-connect/certs")
        fingerprints = [hashlib.sha1(base64.b64decode(key["x5c"][0])).hexdigest()
                        for key in jwks.get("keys", []) if key.get("x5c")]
        if not fingerprints:
            raise RuntimeError("Keycloak JWKS has no signing certificates")
        return list(dict.fromkeys(fingerprints))[:5]

    def close(self):
        if self.namespace and self.resource_name:
            try:
                self._run(oc_cmd("delete", "deployment,service,route", "-l", f"app={self.resource_name}",
                                 "-n", self.namespace, "--ignore-not-found", "--wait=false"),
                          capture_output=True, text=True, timeout=30)
            except Exception as exc:
                log.warning("Keycloak cleanup failed: %s", exc)
            self.resource_name = None

    def install_keycloak(self):
        out = self._run(
                "podman run -d --name keycloak -p 8180:8180 -e KEYCLOAK_ADMIN=admin -e KEYCLOAK_ADMIN_PASSWORD=admin quay.io/keycloak/keycloak:22.0.0 start-dev --http-port 8180",
                shell = True,
                capture_output=True,
                text=True,
                timeout=60
            )
        if out.returncode != 0:
            raise Exception("keycloak deployment failed")
        return out

    def _token(self, data):
        payload = self._request_json("POST", "/realms/master/protocol/openid-connect/token", data=data)
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("Keycloak token response has no access_token")
        return token

    def get_web_access_token(self):
        return self._token({"grant_type": "client_credentials", "client_id": self.client_id,
                            "client_secret": self.client_secret, "scope": "openid"})

    def get_initial_web_access_token(self):
        return self._token({"username": "admin", "password": self.admin_password,
                            "grant_type": "password", "client_id": "admin-cli"})

    def introspect_token(self, access_token):
        out = self._run(
                f'curl --show-error --fail -d "token={self.access_token}" -u "{self.client_id}:{self.client_secret}" {self.base_url}/realms/master/protocol/openid-connect/token/introspect | jq .',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("token introspection failed")
        log.info(out.stdout)
        json_out = self._json_output(out)
        return json_out

    def create_client(self, client_representation=None):
        default_client_representation = {
            "clientId": self.client_id,
            "enabled": "true",
            "consentRequired": "false",
            "protocol": "openid-connect",
            "standardFlowEnabled": "true",
            "implicitFlowEnabled": "false",
            "directAccessGrantsEnabled": "true",
            "publicClient": "false",
            "secret": self.client_secret,
            "serviceAccountsEnabled": "true",
        }
        if client_representation:
            default_client_representation.update(client_representation)
        out = self._run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/clients  -d \'{json.dumps(default_client_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("client creation failed")
        return out.stdout

    def get_roles(self):
        out = self._run(
                f'curl --show-error --fail -X GET -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/roles | jq .',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get realm roles")
        json_out = self._json_output(out)
        return json_out

    def get_service_account_user_id(self, client_name):
        out = self._run(
                f'curl --show-error --fail -X GET -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/users/?username=service-account-{client_name}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get service account user")
        json_out = self._json_output(out)
        return json_out

    def add_service_account_roles_to_client(self, client_name):
        service_account_details = self.get_service_account_user_id(client_name)
        service_account_user_id = service_account_details[0]["id"]
        roles = self.get_roles()
        out = self._run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/users/{service_account_user_id}/role-mappings/realm --data-raw \'{json.dumps(roles)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to add service account roles to client")
        return True

    def get_openid_configuration(self):
        out = self._run(
                f"curl --show-error --fail {self.base_url}/realms/master/.well-known/openid-configuration | jq -r .jwks_uri",
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get openid configuration")
        return out

    def get_certs(self):
        out = self._run(
                f"curl --show-error --fail {self.base_url}/realms/master/protocol/openid-connect/certs | jq .",
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get keycloak certs")
        return out

    def get_user(self, username="admin"):
        out = self._run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/users/?username={username}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get users")
        log.info(out.stdout)
        out = self._json_output(out)
        if len(out) == 0:
            raise Exception("No user found with the given name")
        return out

    def set_user_attributes(self, attributes, username):
        user = self.get_user(username)[0]
        user_id = user["id"]
        attributes = json.dumps(attributes)
        attributes = json.dumps(attributes)
        out = self._run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/users/{user_id} -d \'{{"id": "{user_id}","username":"{username}","attributes": {{"https://aws.amazon.com/tags":{attributes}}}}}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to add attributes to user")
        return out

    def remove_user_attributes(self, username):
        user = self.get_user(username)[0]
        user_id = user["id"]
        out = self._run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/users/{user_id} -d \'{{"id": "{user_id}","username":"{username}","attributes": {{}}}}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to add attributes to user")
        return out

    def set_audience_in_token(
        self, client_name, client_scope_name, protocol_mapper_name
    ):
        client_scope_representation = {
            "attributes": {
                "display.on.consent.screen": "true",
                "include.in.token.scope": "true",
            },
            "name": client_scope_name,
            "description": "scope to set audience in token",
            "protocol": "openid-connect",
            "type": "default",
        }
        self.create_client_scope(client_scope_representation)
        client_scope_id = self.get_client_scope(client_scope_name)["id"]
        protocol_mapper_representation = {
            "protocol": "openid-connect",
            "protocolMapper": "oidc-audience-mapper",
            "name": protocol_mapper_name,
            "config": {
                "included.client.audience": client_name,
                "included.custom.audience": "",
                "id.token.claim": "true",
                "access.token.claim": "true",
            },
        }
        self.create_protocol_mapper(client_scope_id, protocol_mapper_representation)
        self.add_client_scope_to_client(client_name, client_scope_name)
        return True

    def set_session_tags_in_token(self, client_name):
        client_scope_representation = {
            "attributes": {
                "display.on.consent.screen": "true",
                "include.in.token.scope": "true",
            },
            "name": "session_tags_scope",
            "description": "scope to set session tags in token",
            "protocol": "openid-connect",
            "type": "default",
        }
        self.create_client_scope(client_scope_representation)
        client_scope_id = self.get_client_scope("session_tags_scope")["id"]
        protocol_mapper_representation = {
            "protocol": "openid-connect",
            "protocolMapper": "oidc-usermodel-attribute-mapper",
            "name": "https://aws.amazon.com/tags",
            "config": {
                "user.attribute": "https://aws.amazon.com/tags",
                "claim.name": "https://aws\\.amazon\\.com/tags",
                "jsonType.label": "JSON",
                "id.token.claim": "true",
                "access.token.claim": "true",
                "userinfo.token.claim": "true",
                "multivalued": "true",
                "aggregate.attrs": "false",
            },
        }
        self.create_protocol_mapper(client_scope_id, protocol_mapper_representation)
        self.add_client_scope_to_client(client_name, "session_tags_scope")
        return True

    def create_client_scope(self, client_scope_representation):
        out = self._run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/client-scopes -d \'{json.dumps(client_scope_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("client scope creation failed")
        return out

    def get_client_scope(self, client_scope_name=None):
        out = self._run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/client-scopes/',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get client scopes")
        client_scope_json = self._json_output(out)
        if client_scope_name:
            for scope in client_scope_json:
                if scope["name"] == client_scope_name:
                    return scope
            raise Exception(f"client scope with name '{client_scope_name}' not found")
        return client_scope_json

    def create_protocol_mapper(self, client_scope_id, protocol_mapper_representation):
        out = self._run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/client-scopes/{client_scope_id}/protocol-mappers/models -d \'{json.dumps(protocol_mapper_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to create protocol mapper for client scope")
        return out

    def get_client(self, client_name=None):
        out = self._run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/clients',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get clients")
        clients_json = self._json_output(out)
        if client_name:
            for client in clients_json:
                if client["clientId"] == client_name:
                    return client
            raise Exception(f"client scope with name '{client_name}' not found")
        return clients_json

    def add_client_scope_to_client(self, client_name, client_scope_name):
        client_scope_id = self.get_client_scope(client_scope_name)["id"]
        client_id = self.get_client(client_name)["id"]
        out = self._run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/clients/{client_id}/default-client-scopes/{client_scope_id}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to add client scope to client")
        return out

    def realm_keys_workaround(self):
        """
        This is a workaround to update rsa-enc-generated realm key with priority 90 and keysize 1024
        to avoid unnecessary failures like using wrong certificate i.e., enc certificate instead of sig certificate
            that leads to "invalid  padding", "wrong signature length", "signature length long"..
        refer https://tracker.ceph.com/issues/54562
        """
        # updating rsa-enc-generated realm key keysize
        config_overrides = {"keySize": ["1024"], "priority": ["90"]}
        rsa_enc_generated_key_metadata_representation = self.get_realm_key(
            key_name="rsa-enc-generated"
        )
        rsa_enc_generated_key_id = rsa_enc_generated_key_metadata_representation["id"]
        rsa_enc_generated_key_metadata_representation["config"].update(config_overrides)
        self.update_realm_key(
            rsa_enc_generated_key_id, rsa_enc_generated_key_metadata_representation
        )
        return True

    def get_realm_key(self, key_name=None):
        out = self._run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/components?type=org.keycloak.keys.KeyProvider',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get realm keys")
        keys_json = self._json_output(out)
        if key_name:
            for key in keys_json:
                if key["name"] == key_name:
                    return key
            raise Exception(f"realm key with name '{key_name}' not found")
        return keys_json

    def get_realm_key_by_id(self, key_id):
        out = self._run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/components/{key_id}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to get realm key by id")
        keys_json = self._json_output(out)
        return keys_json

    def update_realm_key(self, key_id, key_metadata_representation):
        out = self._run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master/components/{key_id} -d \'{json.dumps(key_metadata_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to update realm key")
        return out.stdout.strip

    def update_realm_token_lifespan(self):
        realm_representation = {
            "accessTokenLifespan": 3600,
            "accessTokenLifespanForImplicitFlow": 3600,
        }
        self.update_realm(realm_representation)
        return True

    def update_realm(self, realm_representation):
        out = self._run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" {self.base_url}/admin/realms/master -d \'{json.dumps(realm_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode != 0:
            raise Exception("failed to update realm")
        return out.stdout.strip