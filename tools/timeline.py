#!/usr/bin/env python3
"""Ticket timeline: what the agent decided, and when, for every ticket.

    python3 -m tools.timeline                  write agent-data/timeline.html (one snapshot)
    python3 -m tools.timeline --serve 8765     live page on http://127.0.0.1:8765, refreshed every 15 s

Sources, all read-only: the agent's decision log (decisions.jsonl), each ticket's
creation time from Azure Boards, and each run's stages from Azure Pipelines.
Times are in minutes since the ticket was created, against the two deadlines of
the brief: an answer within 10 minutes, the URLs within 45.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.devops import Stage  # noqa: E402
from agent.httpclient import HttpError  # noqa: E402

PAGE = Path(__file__).resolve().with_name("timeline.html")
ANSWER_DEADLINE_MIN = 10
URLS_DEADLINE_MIN = 45
# Decisions that put the URLs on the ticket.
DELIVERED = ("publish-urls", "duplicate")
# Decisions that start a pipeline run, and which pipeline.
RUN_KINDS = {"deploy": "deploy", "decommission": "destroy"}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_decisions(path: Path) -> list[dict]:
    """Decision log lines; a missing file or a broken line is skipped, never fatal."""
    if not path.exists():
        return []
    decisions = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("ticket"), int) and parse_time(entry.get("ts")):
            decisions.append(entry)
    return decisions


def _minutes(moment: datetime | None, origin: datetime) -> float | None:
    return None if moment is None else round((moment - origin).total_seconds() / 60, 2)


def _detail(entry: dict) -> dict:
    keys = ("to", "slug", "run", "attempt", "problems", "active", "of", "why", "reason", "source", "result")
    return {k: entry[k] for k in keys if entry.get(k) not in (None, "", [])}


def build_timeline(
    decisions: list[dict],
    tickets: dict[int, dict],
    stages: dict[int, list[Stage]],
    now: datetime,
) -> dict:
    """The page's data. tickets: id -> {"created", "title", "state"} from Boards
    (a ticket missing there falls back to its first decision's time)."""
    by_ticket: dict[int, list[dict]] = {}
    for entry in sorted(decisions, key=lambda e: e["ts"]):
        by_ticket.setdefault(entry["ticket"], []).append(entry)

    rows = []
    for ticket_id, entries in sorted(by_ticket.items()):
        meta = tickets.get(ticket_id, {})
        created = parse_time(meta.get("created")) or parse_time(entries[0]["ts"])
        events = [
            {
                "min": _minutes(parse_time(e["ts"]), created),
                "ts": e["ts"],
                "decision": e.get("decision", e.get("msg", "")),
                "detail": _detail(e),
            }
            for e in entries
        ]
        runs = []
        for e in entries:
            kind = RUN_KINDS.get(e.get("decision", ""))
            run_id = e.get("run")
            if kind is None or not isinstance(run_id, int) or run_id < 0:
                continue
            runs.append(
                {
                    "id": run_id,
                    "kind": kind,
                    "stages": [
                        {
                            "name": s.name,
                            "label": s.label,
                            "state": s.state,
                            "result": s.result,
                            "start": _minutes(parse_time(s.start), created),
                            "end": _minutes(parse_time(s.finish), created),
                        }
                        for s in stages.get(run_id, [])
                        if s.start  # a skipped stage never started: nothing to draw
                    ],
                }
            )
        first_answer = events[0]["min"] if events else None
        delivered = next((ev["min"] for ev in events if ev["decision"] in DELIVERED), None)
        last_state = next((e["to"] for e in reversed(entries) if e.get("to")), None)
        rows.append(
            {
                "id": ticket_id,
                "title": meta.get("title", ""),
                "boardState": meta.get("state", ""),
                "agentState": last_state,
                "created": created.isoformat(),
                "ageMin": _minutes(now, created),
                "firstAnswerMin": first_answer,
                "urlsMin": delivered,
                "events": events,
                "runs": runs,
            }
        )
    return {"generated": now.isoformat(timespec="seconds"), "kpis": kpis(rows), "tickets": rows}


def kpis(rows: list[dict]) -> dict:
    answers = [r["firstAnswerMin"] for r in rows if r["firstAnswerMin"] is not None]
    delivered = [r["urlsMin"] for r in rows if r["urlsMin"] is not None]
    decisions = [ev["decision"] for r in rows for ev in r["events"]]
    deployed = decisions.count("publish-urls")
    failed = decisions.count("deploy-failed")
    return {
        "tickets": len(rows),
        "answerMedianMin": round(statistics.median(answers), 1) if answers else None,
        "answerWithinDeadline": sum(1 for a in answers if a <= ANSWER_DEADLINE_MIN),
        "answered": len(answers),
        "urlsMedianMin": round(statistics.median(delivered), 1) if delivered else None,
        "urlsWithinDeadline": sum(1 for d in delivered if d <= URLS_DEADLINE_MIN),
        "delivered": len(delivered),
        "deployments": deployed,
        "failedDeployments": failed,
        "retries": decisions.count("retry-deploy"),
        "deadlines": {"answer": ANSWER_DEADLINE_MIN, "urls": URLS_DEADLINE_MIN},
    }


def render(data: dict) -> str:
    """Self-contained page: the data is embedded, no request needed to display it."""
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return PAGE.read_text(encoding="utf-8").replace("/*TIMELINE_DATA*/null", payload, 1)


class Source:
    """Fetches the data from the decision log and Azure DevOps (read-only)."""

    def __init__(self, devops, decisions_path: Path) -> None:
        self.devops = devops
        self.decisions_path = decisions_path
        self._finished_stages: dict[int, list[Stage]] = {}  # a finished run never changes

    def collect(self) -> dict:
        decisions = load_decisions(self.decisions_path)
        ids = sorted({d["ticket"] for d in decisions})
        tickets = {}
        for item in self.devops.get_work_items(ids) if ids else []:
            fields = item.get("fields", {})
            tickets[int(item["id"])] = {
                "created": fields.get("System.CreatedDate"),
                "title": fields.get("System.Title", ""),
                "state": fields.get("System.State", ""),
            }
        stages = {}
        for run_id in sorted({d["run"] for d in decisions if isinstance(d.get("run"), int) and d["run"] > 0}):
            if run_id in self._finished_stages:
                stages[run_id] = self._finished_stages[run_id]
                continue
            try:
                found = self.devops.get_stages(run_id)
            except (HttpError, OSError) as exc:  # run deleted by retention, network glitch
                print(f"stages of run {run_id} unavailable: {exc}", file=sys.stderr)
                found = []
            if found and all(s.state == "completed" for s in found):
                self._finished_stages[run_id] = found
            stages[run_id] = found
        return build_timeline(decisions, tickets, stages, datetime.now(UTC))


def serve(source: Source, port: int, refresh_seconds: int = 15) -> None:
    cache: dict[str, object] = {"at": 0.0, "body": b""}
    lock = threading.Lock()

    def data_json() -> bytes:
        with lock:
            if time.monotonic() - float(cache["at"]) > refresh_seconds:
                cache["body"] = json.dumps(source.collect(), ensure_ascii=False).encode("utf-8")
                cache["at"] = time.monotonic()
            return bytes(cache["body"])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            if self.path == "/data.json":
                body, kind = data_json(), "application/json"
            elif self.path in ("/", "/index.html"):
                body, kind = PAGE.read_bytes(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:  # quiet console
            pass

    # Loopback only: the page shows ticket titles, it is not for the network.
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"timeline on http://127.0.0.1:{port} (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument("--decisions", help="decision log (default: <AGENT_DATA_DIR>/decisions.jsonl)")
    parser.add_argument("--out", help="output page (default: <AGENT_DATA_DIR>/timeline.html)")
    parser.add_argument("--serve", type=int, metavar="PORT", help="serve a live page instead of writing a file")
    args = parser.parse_args(argv)

    from agent.config import load_config
    from agent.devops import DevOpsClient

    cfg = load_config(dotenv_path=args.env_file)
    decisions = Path(args.decisions) if args.decisions else cfg.data_dir / "decisions.jsonl"
    source = Source(DevOpsClient(cfg.org_url, cfg.project, cfg.pat), decisions)
    if args.serve:
        serve(source, args.serve)
        return 0
    out = Path(args.out) if args.out else cfg.data_dir / "timeline.html"
    out.write_text(render(source.collect()), encoding="utf-8")
    print(f"written: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
