#!/usr/bin/env python3
"""Exercise RGW user and per-bucket object-count/size quotas with isolated users."""
import argparse
import json
import logging
import subprocess
import time
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from oc_utils import add_kubeconfig_arg, apply_kubeconfig_from_args, oc_cmd
from rgw_admin import add_rgw_site_args, rgw_realm_zone_cmd_args

log = logging.getLogger(__name__)
CASES = [(scope, limit) for scope in ("user", "bucket") for limit in ("objects", "size")]


class QuotaTester:
    """Use a fresh owner for every case; never change quotas on supplied users."""

    def __init__(self, endpoint, namespace=None, pod=None, realm=None, zonegroup=None,
                 zone=None, region="us-east-1", verify_ssl=True, cleanup=True,
                 propagation_timeout=45):
        self.endpoint = endpoint
        self.namespace = namespace
        self.pod = pod
        self.site = rgw_realm_zone_cmd_args(realm, zonegroup, zone)
        self.region = region
        self.verify_ssl = verify_ssl
        self.cleanup = cleanup
        self.propagation_timeout = propagation_timeout

    def admin(self, *args):
        command = ["radosgw-admin", *args, *self.site]
        if self.pod:
            command = oc_cmd("exec", "-n", self.namespace, self.pod, "--", *command)
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        if result.returncode:
            # user create returns credentials: never print command stdout on failure.
            raise RuntimeError(f"radosgw-admin {' '.join(args[:2])} failed: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def quota(self, uid, scope, action, bucket, limit=None):
        target = [f"--uid={uid}"] if scope == "user" else [f"--bucket={bucket}"]
        args = ["quota", action, f"--quota-scope={scope}", *target]
        if action == "set":
            args += [f"--max-objects={2 if limit == 'objects' else -1}",
                     "--max-size=16384B" if limit == "size" else "--max-size=-1"]
        self.admin(*args)

    def assert_quota(self, uid, scope, bucket, limit, enabled):
        if scope == "user":
            value = self.admin("user", "info", f"--uid={uid}")["user_quota"]
        else:
            value = self.admin("bucket", "stats", f"--bucket={bucket}")["bucket_quota"]
        expected = {"enabled": enabled, "max_objects": 2 if limit == "objects" else -1,
                    "max_size": 16384 if limit == "size" else -1}
        for key, wanted in expected.items():
            if value.get(key) != wanted:
                raise AssertionError(f"{scope} quota {key}: expected {wanted}, got {value.get(key)}")

    def wait_for_write(self, client, bucket, key, data, blocked, uid):
        """Poll only quota propagation; auth/network/server errors fail immediately.

        Remove accepted probes while waiting for enforcement so they do not inflate
        usage or turn subsequent probes into overwrites of existing objects.
        """
        deadline = time.monotonic() + self.propagation_timeout
        while True:
            self.admin("user", "stats", f"--uid={uid}", "--sync-stats")
            try:
                client.put_object(Bucket=bucket, Key=key, Body=data)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "QuotaExceeded":
                    raise
                if blocked:
                    return
            else:
                if not blocked:
                    response = client.get_object(Bucket=bucket, Key=key)
                    try:
                        if response["Body"].read() != data:
                            raise AssertionError("Recovered write payload did not round-trip")
                    finally:
                        response["Body"].close()
                    return
                client.delete_object(Bucket=bucket, Key=key)
            if time.monotonic() >= deadline:
                wanted = "QuotaExceeded" if blocked else "a successful write after disabling quota"
                raise AssertionError(f"Timed out waiting for {wanted} ({self.propagation_timeout}s)")
            time.sleep(2)

    def run_case(self, scope, limit):
        uid = f"quota-{scope}-{limit}-{uuid.uuid4().hex[:12]}"
        buckets = [f"{uid}-a", f"{uid}-b"]
        client = None
        # Mark ownership before creation so partial setup failures are cleaned too.
        try:
            user = self.admin("user", "create", f"--uid={uid}", "--display-name=RGW quota test")
            keys = user["keys"][0]
            client = boto3.client(
                "s3", endpoint_url=self.endpoint, region_name=self.region,
                aws_access_key_id=keys["access_key"], aws_secret_access_key=keys["secret_key"],
                verify=self.verify_ssl,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                              retries={"total_max_attempts": 1}, connect_timeout=10, read_timeout=20),
            )
            # Disable inherited per-user defaults so each case isolates one scope.
            for kind in ("user", "bucket"):
                self.admin("quota", "disable", f"--quota-scope={kind}", f"--uid={uid}")
            for bucket in buckets:
                client.create_bucket(Bucket=bucket)
            payload = b"q" * (8192 if limit == "size" else 1)
            # User limits aggregate both buckets. Bucket limits fill only bucket A.
            for index in range(2):
                target = buckets[index] if scope == "user" else buckets[0]
                client.put_object(Bucket=target, Key=f"seed-{index}", Body=payload)
            # Seed and sync before enabling: another RGW must not cache an empty
            # owner while baseline writes are still landing on different gateways.
            self.admin("user", "stats", f"--uid={uid}", "--sync-stats")
            self.quota(uid, scope, "disable", buckets[0])
            self.quota(uid, scope, "set", buckets[0], limit)
            self.assert_quota(uid, scope, buckets[0], limit, False)
            self.quota(uid, scope, "enable", buckets[0])
            self.assert_quota(uid, scope, buckets[0], limit, True)
            self.wait_for_write(client, buckets[0], "over-limit", payload, True, uid)
            if scope == "bucket":
                # A quota on A must not prevent the same owner writing to B.
                client.put_object(Bucket=buckets[1], Key="unrestricted", Body=payload)
            self.quota(uid, scope, "disable", buckets[0])
            self.assert_quota(uid, scope, buckets[0], limit, False)
            self.wait_for_write(client, buckets[0], "after-disable", payload, False, uid)
            log.info("PASS: %s quota / %s: config, baseline writes, enforcement, disable recovery", scope, limit)
        finally:
            if client is not None:
                client.close()
            if self.cleanup:
                self.admin("user", "rm", f"--uid={uid}", "--purge-data")
            else:
                log.info("Retained quota test resources owned by %s", uid)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocp-mode", action="store_true")
    parser.add_argument("--namespace", default="openshift-storage")
    parser.add_argument("--endpoint-url", help="S3 endpoint; discovered in OCP mode if omitted")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--no-verify-ssl", action="store_true")
    parser.add_argument("--no-cleanup", action="store_true")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    parser.add_argument("--propagation-timeout", type=int, default=45,
                        help="Seconds to wait for each quota transition (default: 45)")
    add_rgw_site_args(parser)
    add_kubeconfig_arg(parser)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.propagation_timeout <= 0:
        parser.error("--propagation-timeout must be positive")
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")
    apply_kubeconfig_from_args(args)
    pod = None
    if args.ocp_mode:
        from helpers.ocp_discovery import find_ceph_tools_pod, get_rgw_endpoint, discover_rgw_site_config
        pod, args.namespace = find_ceph_tools_pod(args.namespace)
        if not pod:
            raise RuntimeError("No Ceph toolbox pod found")
        args.endpoint_url = args.endpoint_url or get_rgw_endpoint(args.namespace)
        if not all((args.rgw_realm, args.rgw_zonegroup, args.rgw_zone)):
            realm, zonegroup, zone = discover_rgw_site_config(pod, args.namespace)
            args.rgw_realm = args.rgw_realm or realm
            args.rgw_zonegroup = args.rgw_zonegroup or zonegroup
            args.rgw_zone = args.rgw_zone or zone
        if not all((args.rgw_realm, args.rgw_zonegroup, args.rgw_zone)):
            raise RuntimeError("Incomplete RGW site discovery; supply --rgw-realm, --rgw-zonegroup and --rgw-zone")
    if not args.endpoint_url:
        parser.error("--endpoint-url is required outside OCP mode")
    tester = QuotaTester(args.endpoint_url, args.namespace, pod, args.rgw_realm,
                         args.rgw_zonegroup, args.rgw_zone, args.region,
                         not args.no_verify_ssl, not args.no_cleanup, args.propagation_timeout)
    failed = 0
    for scope, limit in CASES:
        try:
            tester.run_case(scope, limit)
        except Exception:
            failed += 1
            log.exception("FAIL: %s quota / %s", scope, limit)
    log.info("QUOTA SUMMARY: %d/%d passed", len(CASES) - failed, len(CASES))
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
