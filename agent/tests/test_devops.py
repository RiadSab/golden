import base64
import io
import json
import unittest
import zipfile

from agent.devops import DevOpsClient, build_wiql
from agent.httpclient import HttpClient, HttpError, Response


class Recorder:
    """Fake transport: records requests, replays queued responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout):
        self.requests.append(req)
        item = self.responses.pop(0)
        if len(item) == 3:
            status, headers, body = item
        else:
            status, body = item
            headers = {}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        return Response(status, headers, body)


def client(*responses, dry_run=False):
    rec = Recorder(*responses)
    http = HttpClient(rec, retries=2, sleep=lambda s: None)
    return DevOpsClient("https://dev.azure.com/org", "equipe golden", "pat123", http=http, dry_run=dry_run), rec


class WiqlTests(unittest.TestCase):
    def test_filters_and_quote_escaping(self):
        wiql = build_wiql(("Issue", "Task"), "interne", "2026-12-19", "equipe-golden\\Demandes")
        self.assertIn("[System.WorkItemType] IN ('Issue', 'Task')", wiql)
        self.assertIn("NOT [System.Tags] CONTAINS 'interne'", wiql)
        self.assertIn("[System.CreatedDate] >= '2026-12-19'", wiql)
        self.assertIn("UNDER 'equipe-golden\\Demandes'", wiql)
        self.assertIn("CONTAINS 'it''s'", build_wiql(ignore_tag="it's"))

    def test_default_is_the_whole_project(self):
        self.assertEqual(
            build_wiql(),
            "SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project ORDER BY [System.Id] ASC",
        )


class ClientTests(unittest.TestCase):
    def test_auth_header_and_project_quoting(self):
        devops, rec = client((200, {"workItems": [{"id": 3}, {"id": 5}]}))
        self.assertEqual(devops.query_ids("SELECT 1"), [3, 5])
        req = rec.requests[0]
        self.assertTrue(req.full_url.startswith("https://dev.azure.com/org/equipe%20golden/_apis/wit/wiql"))
        self.assertNotIn("$top=", req.full_url)
        expected = "Basic " + base64.b64encode(b":pat123").decode()
        self.assertEqual(req.get_header("Authorization"), expected)

    def test_query_ids_with_explicit_top(self):
        devops, rec = client((200, {"workItems": [{"id": 1}]}))
        self.assertEqual(devops.query_ids("SELECT 1", top=50), [1])
        self.assertIn("$top=50", rec.requests[0].full_url)

    def test_comments_pagination_follows_continuation_token(self):
        devops, rec = client(
            (200, {"comments": [{"id": 1, "text": "first"}], "continuationToken": "tok-2"}),
            (200, {"comments": [{"id": 2, "text": "second"}]}),
        )
        comments = devops.get_comments(42)
        self.assertEqual([c["id"] for c in comments], [1, 2])
        self.assertIn("continuationToken=tok-2", rec.requests[1].full_url)

    def test_http_203_and_html_login_pages_fail_cleanly(self):
        devops_203, rec_203 = client((203, b"<!DOCTYPE html><html>Sign in</html>"))
        with self.assertRaises(HttpError) as ctx:
            devops_203.whoami()
        self.assertEqual((ctx.exception.status, len(rec_203.requests)), (203, 1))

        devops_html, _ = client((200, {"content-type": "text/html; charset=utf-8"}, b"<html>Sign in</html>"))
        with self.assertRaises(HttpError):
            devops_html.whoami()

    def test_identity_id_is_read_once_from_connection_data(self):
        devops, rec = client((200, {"authenticatedUser": {"id": "abc-123", "providerDisplayName": "Agent"}}))
        self.assertEqual(devops.identity_id(), "abc-123")
        self.assertEqual(devops.identity_id(), "abc-123")
        self.assertEqual(len(rec.requests), 1)

        empty, _ = client((200, {"authenticatedUser": {}}))
        with self.assertRaises(HttpError):
            empty.identity_id()

    def test_queue_run_is_never_retried_but_add_comment_is(self):
        devops, rec = client((503, b""), (503, b""), (200, {"id": 9}))
        with self.assertRaises(HttpError):
            devops.queue_run(1, {"appSlug": "x"}, "refs/heads/main")
        self.assertEqual(len(rec.requests), 1)
        devops.add_comment(1, "bonjour")  # 503 then 200
        self.assertEqual(len(rec.requests), 3)

    def test_set_tags_sends_a_json_patch(self):
        devops, rec = client((200, {"id": 1}))
        devops.set_tags(1, ["a", "agent:deployed"], expected_rev=4)
        req = rec.requests[0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.get_header("Content-type"), "application/json-patch+json")
        self.assertEqual(
            json.loads(req.data),
            [
                {"op": "test", "path": "/rev", "value": 4},
                {"op": "replace", "path": "/fields/System.Tags", "value": "a; agent:deployed"},
            ],
        )

    def test_queue_run_with_template_parameters(self):
        devops, rec = client(
            (
                200,
                {
                    "id": 77,
                    "name": "deploy-x-t1-1",
                    "state": "inProgress",
                    "_links": {"web": {"href": "https://run/77"}},
                },
            )
        )
        run = devops.queue_run(9, {"appSlug": "x", "ticketId": 1}, "refs/heads/main")
        self.assertEqual((run.id, run.web_url, run.completed), (77, "https://run/77", False))
        body = json.loads(rec.requests[0].data)
        self.assertEqual(body["templateParameters"], {"appSlug": "x", "ticketId": "1"})
        self.assertEqual(body["resources"]["repositories"]["self"]["refName"], "refs/heads/main")

    def test_retries_on_429_and_5xx_then_succeeds(self):
        devops, rec = client((429, b""), (503, b""), (200, {"value": []}))
        self.assertEqual(devops.get_work_items([1]), [])
        self.assertEqual(len(rec.requests), 3)

    def test_client_errors_are_not_retried(self):
        devops, rec = client((401, b"no"))
        with self.assertRaises(HttpError) as ctx:
            devops.get_comments(1)
        self.assertEqual((ctx.exception.status, len(rec.requests)), (401, 1))

    def test_artifact_json_is_read_from_the_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("urls/urls.json", json.dumps({"front_url": "http://1.2.3.4"}))
        devops, rec = client((200, {"resource": {"downloadUrl": "https://dl/zip"}}), (200, buf.getvalue()))
        self.assertEqual(devops.get_artifact_json(5, "urls", "urls.json"), {"front_url": "http://1.2.3.4"})
        self.assertEqual(rec.requests[1].full_url, "https://dl/zip")

    def test_dry_run_never_writes(self):
        devops, rec = client(dry_run=True)
        devops.add_comment(1, "x")
        devops.set_tags(1, ["a"])
        self.assertEqual(devops.queue_run(1, {"appSlug": "x"}, "refs/heads/main").id, -1)
        self.assertEqual(rec.requests, [])


if __name__ == "__main__":
    unittest.main()


class StageTests(unittest.TestCase):
    def test_stages_in_pipeline_order_without_jobs_or_tasks(self):
        timeline = {
            "records": [
                {
                    "type": "Stage",
                    "identifier": "Infra",
                    "name": "Infra (Terraform)",
                    "state": "inProgress",
                    "result": None,
                    "startTime": "2026-12-20T03:21:04Z",
                    "finishTime": None,
                    "order": 2,
                },
                {"type": "Job", "identifier": "apply", "name": "terraform apply", "order": 1},
                {
                    "type": "Stage",
                    "identifier": "Validate",
                    "name": "Validate",
                    "state": "completed",
                    "result": "succeeded",
                    "startTime": "2026-12-20T03:20:16Z",
                    "finishTime": "2026-12-20T03:20:57Z",
                    "order": 1,
                },
                {
                    "type": "Stage",
                    "identifier": "Cleanup",
                    "name": "Cleanup after failure",
                    "state": "pending",
                    "result": None,
                    "order": 6,
                },
            ]
        }
        devops, rec = client((200, timeline))
        stages = devops.get_stages(180)
        self.assertIn("/_apis/build/builds/180/timeline", rec.requests[0].full_url)
        self.assertEqual([s.name for s in stages], ["Validate", "Infra", "Cleanup"])
        self.assertEqual(stages[1].label, "Infra (Terraform)")
        self.assertEqual(stages[1].state, "inProgress")
        self.assertIsNone(stages[2].start)

    def test_run_without_timeline_yet(self):
        devops, _ = client((200, {"records": None}))
        self.assertEqual(devops.get_stages(5), [])


class CommentTests(unittest.TestCase):
    def test_add_returns_the_new_comment_id(self):
        devops, rec = client((200, {"id": 42, "text": "x"}))
        self.assertEqual(devops.add_comment(7, "<b>x</b>"), 42)
        self.assertEqual(rec.requests[0].get_method(), "POST")

    def test_update_patches_that_comment(self):
        devops, rec = client((200, {"id": 42}))
        devops.update_comment(7, 42, "<b>y</b>")
        req = rec.requests[0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertIn("/_apis/wit/workItems/7/comments/42?api-version=7.1-preview.4", req.full_url)
        self.assertEqual(json.loads(req.data), {"text": "<b>y</b>"})

    def test_dry_run_changes_nothing(self):
        devops, rec = client(dry_run=True)
        self.assertIsNone(devops.add_comment(7, "x"))
        devops.update_comment(7, 42, "y")
        self.assertEqual(rec.requests, [])

    def test_run_finish_time(self):
        devops, _ = client((200, {"id": 9, "state": "completed", "createdDate": "a", "finishedDate": "b"}))
        run = devops.get_run(1, 9)
        self.assertEqual((run.created, run.finished), ("a", "b"))


class PoolAndPipelineTests(unittest.TestCase):
    def test_list_pool_agents_from_org_pool(self):
        devops, rec = client(
            (200, {"value": [{"id": 9, "name": "pool-equipe-golden"}]}),
            (
                200,
                {
                    "value": [
                        {"id": 2, "name": "golden-laptop2", "status": "online", "enabled": True},
                        {
                            "id": 1,
                            "name": "golden-7440",
                            "status": "online",
                            "enabled": True,
                            "assignedRequest": {"requestId": 55},
                            "version": "4.248.0",
                        },
                        {"id": 3, "name": "golden-disabled", "status": "online", "enabled": False},
                    ]
                },
            ),
        )
        agents = devops.list_pool_agents("pool-equipe-golden")
        self.assertIn("/_apis/distributedtask/pools?poolName=pool-equipe-golden", rec.requests[0].full_url)
        self.assertEqual([a.name for a in agents], ["golden-7440", "golden-disabled", "golden-laptop2"])
        self.assertEqual([(a.online, a.busy) for a in agents], [(True, True), (False, False), (True, False)])

    def test_list_pool_agents_falls_back_to_project_queue_on_403(self):
        devops, rec = client(
            (403, b"forbidden"),
            (200, {"value": [{"id": 4, "name": "pool-equipe-golden", "pool": {"id": 9}}]}),
            (200, {"value": [{"id": 1, "name": "golden-7440", "status": "online", "enabled": True}]}),
        )
        agents = devops.list_pool_agents("pool-equipe-golden")
        self.assertEqual(len(agents), 1)
        self.assertTrue(agents[0].online)
        self.assertIn("/_apis/distributedtask/queues?queueName=pool-equipe-golden", rec.requests[1].full_url)

    def test_list_pool_agents_404_when_missing(self):
        devops, _ = client((200, {"value": []}), (200, {"value": []}))
        with self.assertRaises(HttpError) as ctx:
            devops.list_pool_agents("no-such-pool")
        self.assertEqual(ctx.exception.status, 404)

    def test_get_pipeline_and_variable_groups(self):
        devops, _ = client(
            (200, {"id": 22, "name": "deploy"}),
            (
                200,
                {
                    "value": [
                        {"id": 1, "name": "golden-azure", "variables": {"ARM_CLIENT_ID": {"value": "x"}}},
                        {"id": 2, "name": "golden-azure-extra", "variables": {}},
                    ]
                },
            ),
        )
        self.assertEqual(devops.get_pipeline(22)["name"], "deploy")
        groups = devops.get_variable_groups("golden-azure")
        self.assertEqual([g["id"] for g in groups], [1])
