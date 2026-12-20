import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from agent.devops import Stage
from agent.httpclient import HttpError
from tools.timeline import Source, build_timeline, load_decisions, render

CREATED = "2026-12-20T03:17:31.833Z"


def decision(ts, name, **extra):
    return {"ts": ts, "ticket": 177, "decision": name, **extra}


# Ticket 177 as it really happened: two questions, one deployment.
DECISIONS = [
    decision("2026-12-20T03:17:38+00:00", "ask-missing-info", to="waiting-info", problems=["region:missing"]),
    decision("2026-12-20T03:18:39+00:00", "ask-missing-info", to="waiting-info", problems=["app_name:missing"]),
    decision("2026-12-20T03:20:10+00:00", "deploy", to="deploying", slug="inventaire", run=180, attempt=1),
    decision("2026-12-20T03:27:38+00:00", "publish-urls", to="deployed", slug="inventaire", run=180),
]
STAGES = {
    180: [
        Stage(
            "Validate", "Validate", "completed", "succeeded", "2026-12-20T03:20:16.78Z", "2026-12-20T03:20:57.79Z", 1
        ),
        Stage(
            "Infra", "Infra (Terraform)", "completed", "succeeded", "2026-12-20T03:21:04Z", "2026-12-20T03:22:34Z", 2
        ),
        Stage("Cleanup", "Cleanup after failure", "completed", "skipped", None, None, 6),
    ]
}
NOW = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)


class BuildTests(unittest.TestCase):
    def setUp(self):
        tickets = {177: {"created": CREATED, "title": "App deployment", "state": "New"}}
        self.data = build_timeline(DECISIONS, tickets, STAGES, NOW)
        self.row = self.data["tickets"][0]

    def test_times_are_minutes_since_the_ticket_was_created(self):
        self.assertEqual(self.row["firstAnswerMin"], 0.1)  # 6 s after creation
        self.assertEqual(self.row["urlsMin"], 10.1)
        self.assertEqual([e["decision"] for e in self.row["events"]][-1], "publish-urls")
        self.assertEqual(self.row["agentState"], "deployed")

    def test_runs_carry_their_started_stages_only(self):
        (run,) = self.row["runs"]
        self.assertEqual((run["id"], run["kind"]), (180, "deploy"))
        self.assertEqual([s["name"] for s in run["stages"]], ["Validate", "Infra"])  # skipped Cleanup left out
        self.assertEqual(run["stages"][1]["start"], 3.54)

    def test_kpis_against_the_deadlines(self):
        k = self.data["kpis"]
        self.assertEqual((k["tickets"], k["answered"], k["answerWithinDeadline"]), (1, 1, 1))
        self.assertEqual((k["delivered"], k["urlsWithinDeadline"], k["deployments"]), (1, 1, 1))
        self.assertEqual(k["deadlines"], {"answer": 10, "urls": 45})

    def test_ticket_unknown_to_boards_starts_at_its_first_decision(self):
        data = build_timeline(DECISIONS, {}, {}, NOW)
        self.assertEqual(data["tickets"][0]["firstAnswerMin"], 0.0)
        self.assertEqual(data["tickets"][0]["runs"][0]["stages"], [])

    def test_late_delivery_counts_outside_the_deadline(self):
        late = [*DECISIONS[:3], decision("2026-12-20T04:10:00+00:00", "publish-urls", to="deployed", run=180)]
        k = build_timeline(late, {177: {"created": CREATED}}, {}, NOW)["kpis"]
        self.assertEqual((k["delivered"], k["urlsWithinDeadline"]), (1, 0))


class FileTests(unittest.TestCase):
    def test_broken_lines_and_missing_file_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "decisions.jsonl"
            self.assertEqual(load_decisions(path), [])
            path.write_text(json.dumps(DECISIONS[0]) + "\nnot json\n{}\n", encoding="utf-8")
            self.assertEqual(len(load_decisions(path)), 1)

    def test_page_embeds_the_data_without_closing_the_script(self):
        data = build_timeline(DECISIONS, {177: {"created": CREATED, "title": "</script><b>x"}}, STAGES, NOW)
        page = render(data)
        self.assertNotIn("/*TIMELINE_DATA*/null", page)
        self.assertNotIn("</script><b>", page)
        self.assertIn("<\\/script><b>x", page)


class FakeDevOps:
    def get_work_items(self, ids):
        return [{"id": 177, "fields": {"System.CreatedDate": CREATED, "System.Title": "App deployment"}}]

    def get_stages(self, run_id):
        raise HttpError(404, "run deleted")


class SourceTests(unittest.TestCase):
    def test_a_missing_run_does_not_break_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "decisions.jsonl"
            path.write_text("\n".join(json.dumps(d) for d in DECISIONS), encoding="utf-8")
            data = Source(FakeDevOps(), path).collect()
        self.assertEqual(data["tickets"][0]["runs"][0]["stages"], [])
        self.assertEqual(data["tickets"][0]["title"], "App deployment")
