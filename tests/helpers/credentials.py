"""RGW user credential helpers for integration tests."""

import json
import logging
import random
import string
import subprocess

from oc_utils import oc_cmd
from rgw_admin import DEFAULT_RGW_ZONE, DEFAULT_RGW_ZONEGROUP, rgw_zone_flags_string

log = logging.getLogger(__name__)


def generate_user_id(prefix="pytest-user"):
    """Generate a unique RGW user ID."""
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    return f"{prefix}-{suffix}"


def create_rgw_user_ocp(
    pod_name,
    namespace,
    user_id,
    display_name,
    rgw_zonegroup=DEFAULT_RGW_ZONEGROUP,
    rgw_zone=DEFAULT_RGW_ZONE,
    rgw_realm=None,
):
    """
    Create an RGW user via radosgw-admin in a ceph-tools pod.

    Returns:
        dict: user_id, access_key, secret_key or None on failure
    """
    try:
        log.info("Creating RGW user '%s' via OCP pod...", user_id)
        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        rgw_cmd = (
            f"radosgw-admin user create --uid={user_id} "
            f"--display-name='{display_name}' {zone_flags}"
        )
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        user_data = json.loads(result.stdout)

        keys = user_data.get("keys", [])
        if not keys:
            return None

        return {
            "user_id": user_id,
            "access_key": keys[0].get("access_key"),
            "secret_key": keys[0].get("secret_key"),
        }
    except Exception as exc:
        log.error("Error creating RGW user: %s", exc)
        return None


def delete_rgw_user_ocp(
    pod_name,
    namespace,
    user_id,
    rgw_zonegroup=DEFAULT_RGW_ZONEGROUP,
    rgw_zone=DEFAULT_RGW_ZONE,
    rgw_realm=None,
):
    """Delete an RGW user via radosgw-admin."""
    try:
        zone_flags = rgw_zone_flags_string(rgw_zonegroup, rgw_zone, realm=rgw_realm)
        rgw_cmd = f"radosgw-admin user rm --uid={user_id} {zone_flags}"
        cmd = oc_cmd("rsh", "-n", namespace, pod_name, "bash", "-c", rgw_cmd)
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        log.info("Deleted RGW user: %s", user_id)
        return True
    except Exception as exc:
        log.warning("Error deleting RGW user %s: %s", user_id, exc)
        return False
