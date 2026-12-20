#!/usr/bin/env python3
"""Which apps Prometheus should probe: one entry per ticket in state agent:deployed.

    python3 -m tools.monitor_targets                        write agent-data/monitoring/apps.json once
    python3 -m tools.monitor_targets --watch 30             rewrite it every 30 s (what the container runs)
    python3 -m tools.monitor_targets --out /targets/apps.json

The file is in Prometheus file_sd format. Each entry carries the labels ticket,
app, front_url and api_url; prometheus.yml turns every entry into two probes
(the front page, and the API's /health).

Read-only on Azure DevOps. The URLs come from the agent's own FRONT_URL/API_URL
comment (the same check the agent makes: written with its identity), else from
the deploy run's urls artifact. Only AZDO_ORG_URL, AZDO_PROJECT, AZDO_PAT and
AGENT_IDENTITY_IDS are read, from the environment first, then from --env-file.
When Azure DevOps can't be read, the previous file is kept: an app must not
vanish from the dashboard because of a network error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.config import parse_dotenv  # noqa: E402
from agent.devops import DevOpsClient, build_holders_wiql  # noqa: E402
from agent.engine import URL_RE  # noqa: E402
from agent.httpclient import HttpError  # noqa: E402
from agent.ticket import Comment, Ticket  # noqa: E402

SETTINGS = ("AZDO_ORG_URL", "AZDO_PROJECT", "AZDO_PAT", "AGENT_IDENTITY_IDS")
DEFAULT_OUT = ROOT / "agent-data" / "monitoring" / "apps.json"


def log(message: str) -> None:
    print(f"{datetime.now(UTC).isoformat(timespec='seconds')} {message}", file=sys.stderr, flush=True)


def read_settings(env_file: str | None, environ: dict[str, str] | None = None) -> dict[str, str]:
    """The four settings this tool needs. Real environment variables win over the file."""
    values: dict[str, str] = {}
    if env_file and Path(env_file).is_file():
        values.update(parse_dotenv(Path(env_file).read_text(encoding="utf-8")))
    source = os.environ if environ is None else environ
    values.update({k: source[k] for k in SETTINGS if source.get(k)})
    return {k: values.get(k, "").strip() for k in SETTINGS}


class TargetSource:
    """Builds the file_sd entries; remembers each ticket's URLs until its revision changes."""

    def __init__(self, devops, extra_identity_ids: tuple[str, ...] = ()) -> None:
        self.devops = devops
        self.extra_identity_ids = extra_identity_ids
        self._cache: dict[int, tuple[int, tuple[str, str] | None]] = {}

    def _urls(self, t: Ticket) -> tuple[str, str] | None:
        agent_ids = {self.devops.identity_id(), *self.extra_identity_ids}
        t.comments = [Comment.from_api(c, agent_ids=agent_ids) for c in self.devops.get_comments(t.id)]
        urls = t.published_urls()
        if urls is None and t.run_id is not None:
            try:
                data = self.devops.get_artifact_json(t.run_id, "urls", "urls.json") or {}
            except HttpError as exc:
                if exc.status != 404:
                    raise
                data = {}
            urls = (str(data.get("front_url", "")), str(data.get("api_url", "")))
        if urls and all(URL_RE.match(u) for u in urls):
            return urls
        if urls:
            log(f"ticket #{t.id}: URLs not in the expected form, not probed")
        return None

    def targets(self) -> list[dict]:
        ids = self.devops.query_ids(build_holders_wiql(("deployed",)))
        tickets = [Ticket.from_api(item) for item in self.devops.get_work_items(ids)] if ids else []
        entries = []
        for t in sorted(tickets, key=lambda t: t.id):
            if t.agent_state != "deployed":
                continue
            cached = self._cache.get(t.id)
            if cached and cached[0] == t.rev:
                urls = cached[1]
            else:
                urls = self._urls(t)
                self._cache[t.id] = (t.rev, urls)
            if urls is None:
                continue
            front, api = urls
            entries.append(
                {
                    "targets": [f"ticket-{t.id}"],
                    "labels": {"ticket": str(t.id), "app": t.app_slug or "", "front_url": front, "api_url": api},
                }
            )
        live = {t.id for t in tickets}
        self._cache = {k: v for k, v in self._cache.items() if k in live}
        return entries


def render(entries: list[dict]) -> str:
    return json.dumps(entries, indent=2, sort_keys=True) + "\n"


def write_if_changed(path: Path, text: str) -> bool:
    """Atomic write (Prometheus never reads half a file); False when the content is the same."""
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".apps-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)  # Prometheus runs as another user
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def refresh(source: TargetSource, out: Path) -> bool:
    """One pass. False when Azure DevOps couldn't be read (the file is left as it was)."""
    try:
        entries = source.targets()
    except (HttpError, OSError, ValueError) as exc:
        log(f"Azure DevOps not readable, keeping {out.name} as it is: {exc}")
        return False
    if write_if_changed(out, render(entries)):
        apps = ", ".join(f"#{e['labels']['ticket']} {e['labels']['app']}" for e in entries) or "none"
        log(f"{out.name} updated: {len(entries)} app(s) deployed ({apps})")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", default=str(ROOT / ".env"), help="read when a setting is not in the environment")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="file_sd file to write")
    parser.add_argument("--watch", type=int, metavar="SECONDS", help="keep running, one pass every SECONDS")
    args = parser.parse_args(argv)

    settings = read_settings(args.env_file)
    missing = [k for k in SETTINGS[:3] if not settings[k]]
    if missing:
        log("missing settings: " + ", ".join(missing))
        if args.watch:
            time.sleep(60)  # the container restarts us; no tight loop while .env is incomplete
        return 2
    devops = DevOpsClient(settings["AZDO_ORG_URL"], settings["AZDO_PROJECT"], settings["AZDO_PAT"])
    ids = tuple(i.strip() for i in settings["AGENT_IDENTITY_IDS"].split(",") if i.strip())
    source = TargetSource(devops, extra_identity_ids=ids)
    out = Path(args.out)

    if not args.watch:
        return 0 if refresh(source, out) else 1
    interval = max(10, args.watch)
    log(f"writing {out} every {interval} s")
    while True:
        refresh(source, out)
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
