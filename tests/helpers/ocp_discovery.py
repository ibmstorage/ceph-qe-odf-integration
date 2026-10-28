"""OpenShift discovery helpers for RGW integration tests."""

import json
import logging
import subprocess
from typing import Optional, Tuple

from oc_utils import oc_cmd
from rgw_admin import DEFAULT_RGW_REALM, DEFAULT_RGW_ZONE, DEFAULT_RGW_ZONEGROUP

log = logging.getLogger(__name__)

_RGW_ROUTE_KEYWORDS = ("rgw", "cephobjectstore", "objectstore")


def verify_oc_logged_in(timeout=10):
    """Return True when oc whoami succeeds."""
    try:
        subprocess.run(
            oc_cmd("whoami"),
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        return False


def find_ceph_tools_pod(namespace=None):
    """
    Find a ceph-tools pod in the cluster.

    Returns:
        tuple: (pod_name, namespace) or (None, None)
    """
    try:
        if namespace:
            cmd = oc_cmd("get", "pods", "-n", namespace, "-o", "json")
        else:
            cmd = oc_cmd("get", "pods", "-A", "-o", "json")

        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        pods_data = json.loads(result.stdout)

        for item in pods_data.get("items", []):
            pod_name = item.get("metadata", {}).get("name", "")
            pod_namespace = item.get("metadata", {}).get("namespace", "")
            if "ceph-tools" in pod_name.lower():
                log.info("Found ceph-tools pod: %s in namespace: %s", pod_name, pod_namespace)
                return pod_name, pod_namespace

        log.warning("No ceph-tools pod found")
        return None, None
    except Exception as exc:
        log.error("Error finding ceph-tools pod: %s", exc)
        return None, None


def _is_rgw_route(item):
    """Return True when an OpenShift route targets RGW."""
    route_name = item.get("metadata", {}).get("name", "").lower()
    spec = item.get("spec", {})
    to_name = spec.get("to", {}).get("name", "").lower()
    host = spec.get("host", "")
    if not host:
        return False
    return any(
        keyword in route_name or keyword in to_name for keyword in _RGW_ROUTE_KEYWORDS
    )


def _pick_site_name(names):
    """Prefer ODF object-store site names over generic defaults."""
    if not names:
        return None
    for name in names:
        if "cephobjectstore" in name.lower():
            return name
    for name in names:
        if name not in {"default", "ocs-rgw"}:
            return name
    return names[0]


def _radosgw_admin_json(pod_name, namespace, subcommand):
    """Run radosgw-admin in the tools pod and parse JSON output."""
    cmd = oc_cmd(
        "rsh",
        "-n",
        namespace,
        pod_name,
        "bash",
        "-c",
        f"radosgw-admin {subcommand}",
    )
    result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
    return json.loads(result.stdout)


def discover_rgw_site_config(pod_name, namespace) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Discover realm, zonegroup, and zone for the active ODF object store.

    Returns:
        tuple: (realm, zonegroup, zone) — any value may be None on failure
    """
    try:
        realms = _radosgw_admin_json(pod_name, namespace, "realm list").get("realms", [])
        zonegroups = _radosgw_admin_json(pod_name, namespace, "zonegroup list").get(
            "zonegroups", []
        )
        zones = _radosgw_admin_json(pod_name, namespace, "zone list").get("zones", [])

        realm = _pick_site_name(realms)
        zonegroup = _pick_site_name(zonegroups)
        zone = _pick_site_name(zones)
        log.info(
            "Discovered RGW site config: realm=%s zonegroup=%s zone=%s",
            realm,
            zonegroup,
            zone,
        )
        return realm, zonegroup, zone
    except Exception as exc:
        log.warning("Failed to discover RGW site config: %s", exc)
        return None, None, None


def uses_default_site_config(realm, zonegroup, zone) -> bool:
    """Return True when CLI site config was not explicitly overridden."""
    return (
        realm == DEFAULT_RGW_REALM
        and zonegroup == DEFAULT_RGW_ZONEGROUP
        and zone == DEFAULT_RGW_ZONE
    )


def get_rgw_endpoint(namespace):
    """Discover RGW endpoint from OpenShift routes or services."""
    try:
        log.info("Discovering RGW endpoint in namespace: %s", namespace)

        cmd = oc_cmd("get", "route", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        routes_data = json.loads(result.stdout)

        for item in routes_data.get("items", []):
            if not _is_rgw_route(item):
                continue
            spec = item.get("spec", {})
            host = spec.get("host", "")
            tls = spec.get("tls", {})
            protocol = "https" if tls else "http"
            endpoint = f"{protocol}://{host}"
            log.info("Found RGW route: %s", endpoint)
            return endpoint

        log.info("No route found, checking services...")
        cmd = oc_cmd("get", "svc", "-n", namespace, "-o", "json")
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
        services_data = json.loads(result.stdout)

        for item in services_data.get("items", []):
            svc_name = item.get("metadata", {}).get("name", "").lower()
            if not any(keyword in svc_name for keyword in _RGW_ROUTE_KEYWORDS):
                continue
                spec = item.get("spec", {})
                cluster_ip = spec.get("clusterIP", "")
                ports = spec.get("ports", [])
                if ports and cluster_ip:
                    port = ports[0].get("port", 80)
                    endpoint = f"http://{cluster_ip}:{port}"
                    log.info("Found RGW service: %s", endpoint)
                    return endpoint

        log.error("No RGW endpoint found")
        return None
    except Exception as exc:
        log.error("Error getting RGW endpoint: %s", exc)
        return None
