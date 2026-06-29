#!/usr/bin/env python3
"""
Test script for RGW STS AssumeRole and AssumeRoleWithWebIdentity operations
Tests various role permissions and validates S3 operations with assumed credentials
Supports creating RGW users on OCP using oc utility
"""

import argparse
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
    def __init__(
        self,
        client_id="sts_client",
        client_secret="client_secret1",
        ip_addr="localhost",
        attributes=None,
    ):
        """
        Keycloak deployment and administration through curl
        """
        self.client_id = client_id
        self.client_secret = client_secret
        self.ip_addr = ip_addr
        out = subprocess.run(
                "podman ps",
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if "keycloak" in out.stdout:
            log.info("Keycloak is already running. skipping deployment..")
            self.access_token = self.get_web_access_token()
        else:
            self.install_keycloak()
            # out = subprocess.run(
            #        "yum install -y jq",
            #        shell = True,
            #        capture_output=True,
            #        text=True,
            #        timeout=10
            #    )
            # if out.returncode is False:
            #    raise Exception("jq installation failed")
            self.access_token = self.get_initial_web_access_token()
            log.info(self.access_token)
            self.update_realm_token_lifespan()
            self.access_token = self.get_initial_web_access_token()
            set_audience_scope_name = "set_audience_scope"
            set_audience_protocol_mapper_name = "set_audience_protocol_mapper"
            self.set_audience_in_token(
                "account", set_audience_scope_name, set_audience_protocol_mapper_name
            )
            self.create_client()
            self.add_service_account_roles_to_client(client_name=self.client_id)
            self.access_token = self.get_web_access_token()
            self.add_client_scope_to_client(
                client_name=self.client_id, client_scope_name=set_audience_scope_name
            )
            self.set_session_tags_in_token(self.client_id)
            # Commenting this as its fixed as part of https://bugzilla.redhat.com/show_bug.cgi?id=2237854
            # self.realm_keys_workaround()
        if attributes is None:
            self.remove_user_attributes(username=f"service-account-{self.client_id}")
        else:
            self.set_user_attributes(
                attributes=attributes, username=f"service-account-{self.client_id}"
            )

    def install_keycloak(self):
        out = subprocess.run(
                "podman run -d --name keycloak -p 8180:8180 -e KEYCLOAK_ADMIN=admin -e KEYCLOAK_ADMIN_PASSWORD=admin quay.io/keycloak/keycloak:22.0.0 start-dev --http-port 8180",
                shell = True,
                capture_output=True,
                text=True,
                timeout=60
            )
        if out.returncode is False:
            raise Exception("keycloak deployment failed")
        log.info("sleeping for 60 seconds")
        time.sleep(60)
        return out

    def get_web_access_token(self):
        out = subprocess.run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/x-www-form-urlencoded" -d "scope=openid" -d "grant_type=client_credentials" -d "client_id={self.client_id}" -d "client_secret={self.client_secret}" "http://{self.ip_addr}:8180/realms/master/protocol/openid-connect/token" | jq -r .access_token',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get access token")
        return out.stdout.strip()

    def get_initial_web_access_token(self):
        out = subprocess.run(
                f'curl --show-error --fail --data "username=admin&password=admin&grant_type=password&client_id=admin-cli" http://{self.ip_addr}:8180/realms/master/protocol/openid-connect/token | jq -r .access_token',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get access token")
        log.info(out.stdout)
        return out.stdout.strip()

    def introspect_token(self, access_token):
        out = subprocess.run(
                f'curl --show-error --fail -d "token={self.access_token}" -u "{self.client_id}:{self.client_secret}" http://{self.ip_addr}:8180/realms/master/protocol/openid-connect/token/introspect | jq .',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("token introspection failed")
        log.info(out.stdout)
        json_out = json.loads(out.stdout)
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
        out = subprocess.run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/clients  -d \'{json.dumps(default_client_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("client creation failed")
        return out.stdout

    def get_roles(self):
        out = subprocess.run(
                f'curl --show-error --fail -X GET -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/roles | jq .',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get realm roles")
        json_out = json.loads(out.stdout)
        return json_out

    def get_service_account_user_id(self, client_name):
        out = subprocess.run(
                f'curl --show-error --fail -X GET -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/users/?username=service-account-{client_name}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get service account user")
        json_out = json.loads(out.stdout)
        return json_out

    def add_service_account_roles_to_client(self, client_name):
        service_account_details = self.get_service_account_user_id(client_name)
        service_account_user_id = service_account_details[0]["id"]
        roles = self.get_roles()
        out = subprocess.run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/users/{service_account_user_id}/role-mappings/realm --data-raw \'{json.dumps(roles)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to add service account roles to client")
        return True

    def get_openid_configuration(self):
        out = subprocess.run(
                f"curl --show-error --fail http://{self.ip_addr}:8180/realms/master/.well-known/openid-configuration | jq -r .jwks_uri",
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get openid configuration")
        return out

    def get_certs(self):
        out = subprocess.run(
                f"curl --show-error --fail http://{self.ip_addr}:8180/realms/master/protocol/openid-connect/certs | jq .",
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get keycloak certs")
        return out

    def get_user(self, username="admin"):
        out = subprocess.run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/users/?username={username}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get users")
        log.info(out.stdout)
        out = json.loads(out.stdout)
        if len(out) == 0:
            raise Exception("No user found with the given name")
        return out

    def set_user_attributes(self, attributes, username):
        user = self.get_user(username)[0]
        user_id = user["id"]
        attributes = json.dumps(attributes)
        attributes = json.dumps(attributes)
        out = subprocess.run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/users/{user_id} -d \'{{"id": "{user_id}","username":"{username}","attributes": {{"https://aws.amazon.com/tags":{attributes}}}}}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to add attributes to user")
        return out

    def remove_user_attributes(self, username):
        user = self.get_user(username)[0]
        user_id = user["id"]
        out = subprocess.run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/users/{user_id} -d \'{{"id": "{user_id}","username":"{username}","attributes": {{}}}}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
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
        out = subprocess.run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/client-scopes -d \'{json.dumps(client_scope_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out is False:
            raise Exception("client scope creation failed")
        return out

    def get_client_scope(self, client_scope_name=None):
        out = subprocess.run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/client-scopes/',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get client scopes")
        client_scope_json = json.loads(out.stdout)
        if client_scope_name:
            for scope in client_scope_json:
                if scope["name"] == client_scope_name:
                    return scope
            raise Exception(f"client scope with name '{client_scope_name}' not found")
        return client_scope_json

    def create_protocol_mapper(self, client_scope_id, protocol_mapper_representation):
        out = subprocess.run(
                f'curl --show-error --fail -X POST -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/client-scopes/{client_scope_id}/protocol-mappers/models -d \'{json.dumps(protocol_mapper_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to create protocol mapper for client scope")
        return out

    def get_client(self, client_name=None):
        out = subprocess.run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/clients',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get clients")
        clients_json = json.loads(out.stdout)
        if client_name:
            for client in clients_json:
                if client["clientId"] == client_name:
                    return client
            raise Exception(f"client scope with name '{client_name}' not found")
        return clients_json

    def add_client_scope_to_client(self, client_name, client_scope_name):
        client_scope_id = self.get_client_scope(client_scope_name)["id"]
        client_id = self.get_client(client_name)["id"]
        out = subprocess.run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/clients/{client_id}/default-client-scopes/{client_scope_id}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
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
        out = subprocess.run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/components?type=org.keycloak.keys.KeyProvider',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get realm keys")
        keys_json = json.loads(out.stdout)
        if key_name:
            for key in keys_json:
                if key["name"] == key_name:
                    return key
            raise Exception(f"realm key with name '{key_name}' not found")
        return keys_json

    def get_realm_key_by_id(self, key_id):
        out = subprocess.run(
                f'curl --show-error --fail -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/components/{key_id}',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to get realm key by id")
        keys_json = json.loads(out.stdout)
        return keys_json

    def update_realm_key(self, key_id, key_metadata_representation):
        out = subprocess.run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master/components/{key_id} -d \'{json.dumps(key_metadata_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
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
        out = subprocess.run(
                f'curl --show-error --fail -X PUT -H "Content-Type: application/json" -H "Authorization: bearer {self.access_token}" http://{self.ip_addr}:8180/admin/realms/master -d \'{json.dumps(realm_representation)}\'',
                shell = True,
                capture_output=True,
                text=True,
                timeout=10
            )
        if out.returncode is False:
            raise Exception("failed to update realm")
        return out.stdout.strip