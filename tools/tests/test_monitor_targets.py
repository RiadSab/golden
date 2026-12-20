import json
import tempfile
import unittest
from pathlib import Path

from agent import messages
from agent.httpclient import HttpError
from agent.tests.fakes import FakeDevOps
from tools.monitor_targets import TargetSource, read_settings, refresh, render, write_if_changed

FRONT, API = "http://20.0.0.1", "http://20.0.0.1:8000"


def deployed(devops: FakeDevOps, ticket_id: int, slug: str = "inventaire-rh", run: int = 180, **kw) -> None:
    tags = ("agent:deployed", f"agent:app-{slug}", f"agent:run-{run}")
    devops.add_ticket(ticket_id, "Déploiement", tags=tags, **kw)


class TargetsTests(unittest.TestCase):
    def setUp(self):
        self.devops = FakeDevOps()

    def test_deployed_ticket_with_agent_comment(self):
        deployed(self.devops, 177)
        self.devops.add_comment(177, messages.urls(FRONT, API))
        self.assertEqual(
            TargetSource(self.devops).targets(),
            [
                {
                    "targets": ["ticket-177"],
                    "labels": {"ticket": "177", "app": "inventaire-rh", "front_url": FRONT, "api_url": API},
                }
            ],
        )

    def test_only_deployed_tickets(self):
        self.devops.add_ticket(1, "En cours", tags=("agent:deploying", "agent:app-a", "agent:run-5"))
        self.devops.add_ticket(2, "Sans tag")
        self.devops.add_ticket(3, "Doublon", tags=("agent:duplicate",))
        self.assertEqual(TargetSource(self.devops).targets(), [])

    def test_falls_back_to_the_run_artifact(self):
        deployed(self.devops, 177, run=180)
        self.devops.artifacts[180] = {"front_url": FRONT, "api_url": API}
        [entry] = TargetSource(self.devops).targets()
        self.assertEqual(entry["labels"]["front_url"], FRONT)

    def test_no_urls_anywhere_means_no_probe(self):
        deployed(self.devops, 177, run=180)  # no comment, artifact answers 404
        self.assertEqual(TargetSource(self.devops).targets(), [])

    def test_url_lines_typed_by_a_human_are_ignored(self):
        deployed(self.devops, 177, run=180)
        self.devops.human_comment(177, "FRONT_URL=http://6.6.6.6\nAPI_URL=http://6.6.6.6:8000")
        self.assertEqual(TargetSource(self.devops).targets(), [])

    def test_other_agent_identity_is_trusted_when_configured(self):
        deployed(self.devops, 177)
        self.devops._append_comment(177, messages.urls(FRONT, API), author="33333333-aaaa-4bbb-8ccc-000000000003")
        self.assertEqual(TargetSource(self.devops).targets(), [])
        source = TargetSource(self.devops, extra_identity_ids=("33333333-AAAA-4bbb-8ccc-000000000003",))
        self.assertEqual(len(source.targets()), 1)

    def test_unexpected_urls_are_not_probed(self):
        deployed(self.devops, 177, run=180)
        self.devops.artifacts[180] = {"front_url": "http://x/;rm", "api_url": "file:///etc/passwd"}
        self.assertEqual(TargetSource(self.devops).targets(), [])

    def test_comments_are_read_again_only_when_the_ticket_changes(self):
        deployed(self.devops, 177)
        self.devops.add_comment(177, messages.urls(FRONT, API))
        calls = []
        original = self.devops.get_comments
        self.devops.get_comments = lambda i: calls.append(i) or original(i)
        source = TargetSource(self.devops)
        source.targets()
        source.targets()
        self.assertEqual(calls, [177])
        self.devops.items[177]["rev"] += 1
        source.targets()
        self.assertEqual(calls, [177, 177])


class FileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.out = Path(self.dir.name) / "monitoring" / "apps.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_written_once_then_left_alone(self):
        self.assertTrue(write_if_changed(self.out, render([])))
        self.assertFalse(write_if_changed(self.out, render([])))
        self.assertEqual(json.loads(self.out.read_text()), [])
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o644)
        self.assertEqual([p.name for p in self.out.parent.iterdir()], ["apps.json"])  # no temp file left

    def test_devops_error_keeps_the_previous_file(self):
        devops = FakeDevOps()
        deployed(devops, 177)
        devops.add_comment(177, messages.urls(FRONT, API))
        self.assertTrue(refresh(TargetSource(devops), self.out))
        before = self.out.read_text()

        def down(wiql):
            raise HttpError(503, "Service Unavailable")

        devops.query_ids = down
        self.assertFalse(refresh(TargetSource(devops), self.out))
        self.assertEqual(self.out.read_text(), before)

    def test_app_removed_when_its_ticket_leaves_deployed(self):
        devops = FakeDevOps()
        deployed(devops, 177)
        devops.add_comment(177, messages.urls(FRONT, API))
        source = TargetSource(devops)
        refresh(source, self.out)
        devops.set_tags(177, ["agent:decommissioning", "agent:app-inventaire-rh"])
        refresh(source, self.out)
        self.assertEqual(json.loads(self.out.read_text()), [])


class SettingsTests(unittest.TestCase):
    def test_environment_wins_and_nothing_else_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text("AZDO_ORG_URL=https://file\nAZDO_PAT=from-file\nLLM_API_KEY=not-wanted\n")
            settings = read_settings(str(env_file), environ={"AZDO_PAT": "from-env", "OTHER": "x"})
        self.assertEqual(settings["AZDO_ORG_URL"], "https://file")
        self.assertEqual(settings["AZDO_PAT"], "from-env")
        self.assertNotIn("LLM_API_KEY", settings)
        self.assertEqual(set(settings), {"AZDO_ORG_URL", "AZDO_PROJECT", "AZDO_PAT", "AGENT_IDENTITY_IDS"})


if __name__ == "__main__":
    unittest.main()
