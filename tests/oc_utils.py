"""Shared helpers for OpenShift CLI (oc) invocation."""

import logging
import os

log = logging.getLogger(__name__)

_KUBECONFIG = None


def add_kubeconfig_arg(parser, group=None):
    """Register --kubeconfig on an ArgumentParser or argument group."""
    target = group or parser
    target.add_argument(
        "--kubeconfig",
        help="Path to kubeconfig file for oc commands (default: use current oc context)",
    )


def configure_kubeconfig(kubeconfig):
    """
    Store kubeconfig path for subsequent oc_cmd() calls.

    When kubeconfig is None or empty, oc_cmd() builds plain ``oc`` commands.
    """
    global _KUBECONFIG
    if not kubeconfig:
        _KUBECONFIG = None
        return

    kubeconfig = os.path.expanduser(kubeconfig)
    if not os.path.isfile(kubeconfig):
        raise FileNotFoundError(f"Kubeconfig file not found: {kubeconfig}")

    _KUBECONFIG = kubeconfig
    log.info(f"Using kubeconfig: {kubeconfig}")


def apply_kubeconfig_from_args(args):
    """Configure kubeconfig from a parsed argparse namespace."""
    configure_kubeconfig(getattr(args, "kubeconfig", None))


def oc_cmd(*args):
    """Build an oc command argv list, with --kubeconfig when configured."""
    cmd = ["oc", "--request-timeout=5m"]
    if _KUBECONFIG:
        cmd.extend(["--kubeconfig", _KUBECONFIG])
    cmd.extend(args)
    return cmd
