#!/usr/bin/env python3
"""Tell whether an app's Terraform state belongs to a given ticket.

Usage (from infra/app, after terraform init on apps/<slug>.tfstate):
    state="$(terraform show -json)"
    python3 tools/state_owner.py --ticket <id> <<<"$state"

Every resource the agent creates carries a `ticket` tag (infra/app/main.tf).
Exit codes:
    0  the state is empty, carries no ticket tag, or only this ticket's
    1  the state holds resources of another ticket (their ids are printed)
    2  the input is not `terraform show -json` output

The pipelines use it so that a deployment never adopts, and a cleanup or a
destroy never deletes, an application that belongs to another ticket.
`terraform show -json` contains secrets: only ticket ids are printed.
"""

from __future__ import annotations

import argparse
import json
import sys


def ticket_owners(state: dict) -> set[str]:
    """Values of the `ticket` tag on the managed resources of the state."""
    found: set[str] = set()

    def walk(module: dict) -> None:
        for resource in module.get("resources") or []:
            if resource.get("mode") != "managed":
                continue  # data sources describe shared resources, not ours
            tags = (resource.get("values") or {}).get("tags")
            if isinstance(tags, dict):
                ticket = str(tags.get("ticket") or "").strip()
                if ticket:
                    found.add(ticket)
        for child in module.get("child_modules") or []:
            walk(child)

    walk(((state.get("values") or {}).get("root_module")) or {})
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ticket", required=True, help="ticket id the state should belong to")
    args = parser.parse_args(argv)

    try:
        state = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"state_owner: input is not JSON: {exc.msg}", file=sys.stderr)
        return 2
    if not isinstance(state, dict) or "format_version" not in state:
        print("state_owner: input is not `terraform show -json` output", file=sys.stderr)
        return 2

    others = sorted(ticket_owners(state) - {args.ticket.strip()})
    if others:
        print(f"state belongs to ticket(s) {', '.join(others)}, not to ticket {args.ticket}")
        return 1
    print(f"state is free or belongs to ticket {args.ticket}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
