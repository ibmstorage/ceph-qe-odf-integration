"""Shared RGW site options; omitted values use the cluster's configured defaults."""

import shlex

DEFAULT_RGW_ZONEGROUP = None
DEFAULT_RGW_ZONE = None
DEFAULT_RGW_REALM = None


def _add_option(target, option):
    if option not in target._option_string_actions:
        target.add_argument(option, help=f"RGW {option[6:]} for radosgw-admin")


def add_rgw_zone_args(parser, group=None):
    target = group or parser
    for option in ("--rgw-zonegroup", "--rgw-zone"):
        _add_option(target, option)


def add_rgw_realm_arg(parser, group=None):
    _add_option(group or parser, "--rgw-realm")


def add_rgw_site_args(parser, group=None):
    add_rgw_zone_args(parser, group)
    add_rgw_realm_arg(parser, group)


def rgw_zone_cmd_args(zonegroup=None, zone=None, realm=None):
    args = []
    for option, value in (("--rgw-realm", realm), ("--rgw-zonegroup", zonegroup), ("--rgw-zone", zone)):
        if value:
            args.extend([option, value])
    return args


def rgw_zone_flags_string(zonegroup=None, zone=None, realm=None):
    return shlex.join(rgw_zone_cmd_args(zonegroup, zone, realm))


def rgw_realm_cmd_args(realm=None):
    return rgw_zone_cmd_args(realm=realm)


def rgw_realm_zone_cmd_args(realm=None, zonegroup=None, zone=None):
    return rgw_zone_cmd_args(zonegroup, zone, realm)


def with_rgw_site(command_args, realm=None, zonegroup=None, zone=None):
    """Scope admin operations, including cleanup, without duplicating existing flags."""
    args = list(command_args)
    site = rgw_realm_zone_cmd_args(realm, zonegroup, zone)
    for option, value in zip(site[::2], site[1::2]):
        if not any(arg == option or arg.startswith(option + "=") for arg in args):
            args.extend([option, value])
    return args
