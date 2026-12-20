#!/usr/bin/env python3
"""Turn `terraform output -json` (stdin) into the Ansible inventory and vars.

Usage (from infra/app):
    terraform output -json | python3 tools/tf_to_ansible.py <work_dir>

Writes into <work_dir> (created with mode 0700):
    inventory.ini   host, user, SSH key path, per-run known_hosts
    vars.json       variables for ansible/site.yml (contains the DB password)
The SSH private key itself must already be in <work_dir>/id.

Other inputs come from the environment: APP_SLUG, APP_NAME, APP_VERSION.
Nothing secret is printed.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,28}[a-z0-9]$")
IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def _value(outputs: dict, name: str, default=None):
    item = outputs.get(name)
    if item is None:
        if default is not None:
            return default
        raise SystemExit(f"terraform output '{name}' is missing")
    return item["value"]


def build(outputs: dict, env: dict[str, str], work_dir: Path) -> tuple[str, dict]:
    slug = env.get("APP_SLUG", "")
    if not SLUG_RE.match(slug):
        raise SystemExit("APP_SLUG is missing or invalid")

    host = _value(outputs, "public_ip")
    if not IPV4_RE.match(host):
        raise SystemExit("public_ip output is not an IPv4 address")
    user = _value(outputs, "admin_username")

    key_path = work_dir / "id"
    known_hosts = work_dir / "known_hosts"
    ssh_args = f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={known_hosts}"
    inventory = (
        "[app]\n"
        f"{host} ansible_user={user} ansible_ssh_private_key_file={key_path} "
        f"ansible_ssh_common_args='{ssh_args}'\n"
    )

    variables = {
        "app_slug": slug,
        "app_name": (env.get("APP_NAME") or "").strip() or slug,
        "app_version": env.get("APP_VERSION") or "1.0.0",
        "public_host": host,
        "fqdn": _value(outputs, "fqdn", default="") or "",
        "api_port": int(_value(outputs, "api_port", default=8000)),
        "db_password": _value(outputs, "db_password"),
    }
    return inventory, variables


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    work_dir = Path(argv[1])
    work_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(work_dir, 0o700)

    outputs = json.load(sys.stdin)
    inventory, variables = build(outputs, dict(os.environ), work_dir)

    old_umask = os.umask(0o077)
    try:
        (work_dir / "inventory.ini").write_text(inventory, encoding="utf-8")
        (work_dir / "vars.json").write_text(json.dumps(variables), encoding="utf-8")
    finally:
        os.umask(old_umask)

    print(f"Inventory and vars written for {variables['app_slug']} ({variables['public_host']})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
