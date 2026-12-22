#!/usr/bin/env python3
"""Turn a Cloud Control change request (intent JSON) into an edit of
data/pods_variables.nac.yaml.

Supported change types
  vlan_update     re-address one existing VLAN on one branch
                  params: branch, vlan_id, subnet, appliance_ip
  setting_update  set one per-branch variable on one or all branches
                  params: setting, value, branch (optional, default "all")

The YAML is edited round-trip (ruamel.yaml), so comments, key order and
the !env tags survive. Nothing is applied to Meraki here; the result is a
normal diff that goes through a pull request.

Usage:
  render_intent.py --intent intent.json [--data data/pods_variables.nac.yaml]
                   [--body-file pr_body.md]

Exit codes: 0 rendered, 2 request rejected (reason on stderr and in
rejection.txt), 1 unexpected error.
"""

from __future__ import annotations

import argparse
import io
import ipaddress
import json
import os
import re
import sys
from pathlib import Path

from ruamel.yaml import YAML

# Per-branch variables a setting_update may change, and how to check the value.
ALLOWED_SETTINGS = {
    "syslog_server": "ipv4",
    "syslog_port": "port",
    "netflow_server": "ipv4",
    "netflow_port": "port",
    "dns_server_1": "ipv4",
    "dns_server_2": "ipv4",
}

# VLAN 999 carries device management (see docs/Device_Onboarding_Flow.md).
# Re-addressing it from a workflow can cut the devices off from the cloud.
PROTECTED_VLANS = {999}

CHANGE_ID_RE = re.compile(r"^CC-[A-Za-z0-9._-]{1,48}$")
VLAN_SUBNET_RE = re.compile(r"^vlan(\d+)_subnet$")


class Rejected(Exception):
    """The request is well-formed JSON but not an acceptable change."""


def load_yaml(path: Path):
    yaml = YAML()  # round-trip mode keeps comments, order and !env tags
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    with path.open() as fh:
        return yaml, yaml.load(fh)


def networks(doc) -> list:
    """Branch networks under meraki.domains[].organizations[].networks[].

    Skips entries that are not managed here (the VPN hub is listed with
    managed: false and no variables)."""
    found = []
    for domain in doc.get("meraki", {}).get("domains", []) or []:
        for org in domain.get("organizations", []) or []:
            for net in org.get("networks", []) or []:
                if net.get("managed", True) is False or not hasattr(net.get("variables"), "items"):
                    continue
                found.append(net)
    return found


def find_network(doc, name: str):
    for net in networks(doc):
        if str(net.get("name")) == name:
            return net
    names = ", ".join(str(n.get("name")) for n in networks(doc))
    raise Rejected(f"Unknown branch '{name}'. Known branches: {names}")


def clean_text(value, limit: int) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
    return text[:limit]


def check_ipv4(value, label: str) -> str:
    try:
        return str(ipaddress.IPv4Address(str(value).strip()))
    except ValueError:
        raise Rejected(f"{label} '{value}' is not a valid IPv4 address")


def check_port(value, label: str) -> int:
    try:
        port = int(str(value).strip())
    except ValueError:
        raise Rejected(f"{label} '{value}' is not a port number")
    if not 1 <= port <= 65535:
        raise Rejected(f"{label} {port} is outside 1-65535")
    return port


def vlan_update(doc, params: dict) -> tuple[str, list[tuple[str, str, str, str]]]:
    branch = clean_text(params.get("branch"), 128)
    net = find_network(doc, branch)
    variables = net.get("variables")
    if variables is None:
        raise Rejected(f"Branch '{branch}' has no variables block")

    try:
        vlan_id = int(str(params.get("vlan_id")).strip())
    except ValueError:
        raise Rejected(f"vlan_id '{params.get('vlan_id')}' is not a number")

    if vlan_id in PROTECTED_VLANS:
        raise Rejected(f"VLAN {vlan_id} is the management VLAN and can't be changed from Cloud Control")

    existing = sorted(int(m.group(1)) for k in variables if (m := VLAN_SUBNET_RE.match(str(k))))
    if vlan_id not in existing:
        raise Rejected(
            f"VLAN {vlan_id} does not exist on '{branch}'. "
            f"Existing VLANs: {', '.join(map(str, existing))}. "
            "Adding a new VLAN is a template change and is not handled by vlan_update."
        )

    try:
        subnet = ipaddress.IPv4Network(str(params.get("subnet")).strip(), strict=True)
    except ValueError as exc:
        raise Rejected(f"subnet '{params.get('subnet')}' is not a valid IPv4 network: {exc}")
    if not subnet.is_private:
        raise Rejected(f"subnet {subnet} is not a private (RFC 1918) range")
    if not 16 <= subnet.prefixlen <= 29:
        raise Rejected(f"subnet {subnet} must be between /16 and /29")

    gateway = ipaddress.IPv4Address(check_ipv4(params.get("appliance_ip"), "appliance_ip"))
    if gateway not in subnet or gateway in (subnet.network_address, subnet.broadcast_address):
        raise Rejected(f"appliance_ip {gateway} is not a usable address in {subnet}")

    # The new subnet must not overlap any other VLAN subnet on any branch
    # (all of them are advertised into Auto VPN).
    target_key = f"vlan{vlan_id}_subnet"
    for other in networks(doc):
        other_vars = other.get("variables") or {}
        for key, value in other_vars.items():
            if not VLAN_SUBNET_RE.match(str(key)):
                continue
            if other is net and str(key) == target_key:
                continue
            try:
                other_subnet = ipaddress.IPv4Network(str(value), strict=False)
            except ValueError:
                continue
            if subnet.overlaps(other_subnet):
                raise Rejected(
                    f"subnet {subnet} overlaps {key}={other_subnet} on '{other.get('name')}'"
                )

    ip_key = f"vlan{vlan_id}_appliance_ip"
    old_subnet, old_ip = str(variables.get(target_key)), str(variables.get(ip_key))
    if old_subnet == str(subnet) and old_ip == str(gateway):
        raise Rejected(f"VLAN {vlan_id} on '{branch}' already uses {subnet} / {gateway}; nothing to change")

    variables[target_key] = str(subnet)
    variables[ip_key] = str(gateway)

    title = f"Re-address VLAN {vlan_id} on {branch} to {subnet}"
    changes = [
        (branch, target_key, old_subnet, str(subnet)),
        (branch, ip_key, old_ip, str(gateway)),
    ]
    return title, changes


def setting_update(doc, params: dict) -> tuple[str, list[tuple[str, str, str, str]]]:
    setting = clean_text(params.get("setting"), 64)
    if setting not in ALLOWED_SETTINGS:
        raise Rejected(
            f"setting '{setting}' is not allowed. Allowed: {', '.join(sorted(ALLOWED_SETTINGS))}"
        )

    kind = ALLOWED_SETTINGS[setting]
    value = check_ipv4(params.get("value"), setting) if kind == "ipv4" else check_port(params.get("value"), setting)

    scope = clean_text(params.get("branch") or "all", 128)
    targets = networks(doc) if scope.lower() == "all" else [find_network(doc, scope)]

    changes = []
    for net in targets:
        variables = net.get("variables")
        if variables is None or setting not in variables:
            raise Rejected(f"'{net.get('name')}' has no variable '{setting}'")
        old = str(variables[setting])
        if old != str(value):
            variables[setting] = value
            changes.append((str(net.get("name")), setting, old, str(value)))

    if not changes:
        raise Rejected(f"{setting} is already {value} on {scope}; nothing to change")

    where = "all branches" if scope.lower() == "all" else scope
    return f"Set {setting} to {value} on {where}", changes


HANDLERS = {"vlan_update": vlan_update, "setting_update": setting_update}


def write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            fh.write(f"{name}={value}\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--intent", required=True, type=Path)
    ap.add_argument("--data", default=Path("data/pods_variables.nac.yaml"), type=Path)
    ap.add_argument("--body-file", default=Path("pr_body.md"), type=Path)
    args = ap.parse_args()

    try:
        intent = json.loads(args.intent.read_text())
        if not isinstance(intent, dict):
            raise Rejected("intent must be a JSON object")

        change_id = clean_text(intent.get("change_id"), 64)
        if not CHANGE_ID_RE.match(change_id):
            raise Rejected(f"change_id '{change_id}' must look like CC-1234")
        write_output("change_id", change_id)

        change_type = clean_text(intent.get("change_type"), 32)
        if change_type not in HANDLERS:
            raise Rejected(f"change_type '{change_type}' is not supported. Supported: {', '.join(HANDLERS)}")

        params = intent.get("params")
        if not isinstance(params, dict):
            raise Rejected("params must be a JSON object")

        yaml, doc = load_yaml(args.data)
        title, changes = HANDLERS[change_type](doc, params)

        # Keep any leading blank lines so the diff shows only the real change.
        raw = args.data.read_text()
        prefix = raw[: len(raw) - len(raw.lstrip("\n"))]
        buf = io.StringIO()
        yaml.dump(doc, buf)
        args.data.write_text(prefix + buf.getvalue())

        requested_by = clean_text(intent.get("requested_by"), 100) or "unknown"
        justification = clean_text(intent.get("justification"), 300) or "none given"
        rows = "\n".join(f"| {b} | `{k}` | `{old}` | `{new}` |" for b, k, old, new in changes)
        args.body_file.write_text(
            f"Requested from **Cisco Cloud Control** as `{change_id}`.\n\n"
            f"- **Change type:** `{change_type}`\n"
            f"- **Requested by:** {requested_by}\n"
            f"- **Justification:** {justification}\n\n"
            "| Branch | Variable | Before | After |\n| --- | --- | --- | --- |\n"
            f"{rows}\n"
        )

        full_title = f"[{change_id}] {title}"
        write_output("title", full_title)
        write_output("git_branch", f"cc/{change_id}")
        print(full_title)
        for b, k, old, new in changes:
            print(f"  {b}: {k} {old} -> {new}")
        return 0

    except Rejected as exc:
        msg = str(exc)
        Path("rejection.txt").write_text(msg + "\n")
        print(f"REJECTED: {msg}", file=sys.stderr)
        return 2
    except (json.JSONDecodeError, OSError) as exc:
        Path("rejection.txt").write_text(f"Could not read the request: {exc}\n")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
