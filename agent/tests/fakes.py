"""In-memory stand-ins for Azure DevOps and the LLM, used by the engine tests."""

from __future__ import annotations

import copy
import re

from agent.config import Config
from agent.devops import Run
from agent.httpclient import HttpError
from agent.validate import Extraction


def make_config(**overrides) -> Config:
    values = dict(
        org_url="https://dev.azure.com/org",
        project="equipe-golden",
        pat="not-a-real-token-123",
        deploy_pipeline_id=1,
        destroy_pipeline_id=2,
        azure_location="swedencentral",
        team_name="golden",
        max_apps=2,
    )
    values.update(overrides)
    return Config(**values)


AGENT_ID = "11111111-aaaa-4bbb-8ccc-000000000001"
HUMAN_ID = "22222222-aaaa-4bbb-8ccc-000000000002"


class FakeDevOps:
    def __init__(self) -> None:
        self.items: dict[int, dict] = {}
        self.comments: dict[int, list[dict]] = {}
        self.runs: dict[int, tuple[int, Run]] = {}  # run id -> (pipeline id, run)
        self.queued: list[tuple[int, dict]] = []
        self.artifacts: dict[int, dict] = {}
        self._next_run = 100
        self._next_comment = 1
        self.dry_run = False
        self.stages: dict[int, list] = {}  # run id -> [Stage]
        self.updates: list[tuple[int, int]] = []  # (ticket, comment) edited

    # -- test helpers ------------------------------------------------------
    def add_ticket(
        self,
        ticket_id: int,
        title: str,
        description: str = "",
        state: str = "New",
        tags: tuple[str, ...] = (),
        **fields,
    ) -> None:
        self.items[ticket_id] = {
            "id": ticket_id,
            "rev": 1,
            "fields": {
                "System.WorkItemType": "Issue",
                "System.State": state,
                "System.Title": title,
                "System.Description": description,
                "System.Tags": "; ".join(tags),
                "System.CommentCount": 0,
                **fields,
            },
        }
        self.comments[ticket_id] = []

    def human_comment(self, ticket_id: int, text: str) -> None:
        self._append_comment(ticket_id, text, author=HUMAN_ID)

    def set_state(self, ticket_id: int, state: str) -> None:
        self.items[ticket_id]["fields"]["System.State"] = state
        self.items[ticket_id]["rev"] += 1

    def tags(self, ticket_id: int) -> list[str]:
        raw = self.items[ticket_id]["fields"]["System.Tags"]
        return [t.strip() for t in raw.split(";") if t.strip()]

    def comment_texts(self, ticket_id: int) -> list[str]:
        return [c["text"] for c in self.comments[ticket_id]]

    def finish(self, run_id: int, result: str = "succeeded", front: str | None = None, api: str | None = None) -> None:
        pipeline, run = self.runs[run_id]
        run.state, run.result = "completed", result
        if result == "succeeded" and pipeline == 1:
            self.artifacts[run_id] = {
                "front_url": front or "http://20.0.0.1",
                "api_url": api or "http://20.0.0.1:8000",
            }

    def _append_comment(self, ticket_id: int, text: str, author: str = AGENT_ID) -> None:
        self.comments[ticket_id].append(
            {"id": self._next_comment, "text": text, "createdDate": "", "createdBy": {"id": author}}
        )
        self._next_comment += 1
        item = self.items[ticket_id]
        item["rev"] += 1
        item["fields"]["System.CommentCount"] = len(self.comments[ticket_id])

    # -- DevOpsClient interface ------------------------------------------
    def identity_id(self) -> str:
        return AGENT_ID

    def ticket_url(self, ticket_id: int) -> str:
        return f"https://dev.azure.com/org/equipe-golden/_workitems/edit/{ticket_id}"

    def query_ids(self, wiql: str) -> list[int]:
        """Just enough WIQL for the agent's two queries: their tag conditions."""

        def tags(i: int) -> set[str]:
            return {t.lower() for t in self.tags(i)}

        excluded = re.findall(r"NOT \[System\.Tags\] CONTAINS '([^']*)'", wiql)
        if excluded:  # the agent's own query: ignore tag excluded
            return [i for i in sorted(self.items) if not tags(i) & {e.lower() for e in excluded}]
        wanted = re.findall(r"\[System\.Tags\] CONTAINS '([^']*)'", wiql)
        if wanted:  # tickets holding a slot, whatever the other filters
            return [i for i in sorted(self.items) if tags(i) & {w.lower() for w in wanted}]
        return sorted(self.items)

    def get_work_items(self, ids: list[int]) -> list[dict]:
        return [copy.deepcopy(self.items[i]) for i in ids]

    def get_comments(self, ticket_id: int) -> list[dict]:
        return copy.deepcopy(self.comments[ticket_id])

    def add_comment(self, ticket_id: int, html: str) -> int:
        self._append_comment(ticket_id, html)
        return self.comments[ticket_id][-1]["id"]

    def update_comment(self, ticket_id: int, comment_id: int, html: str) -> None:
        for c in self.comments[ticket_id]:
            if c["id"] == comment_id:
                c["text"] = html
                self.updates.append((ticket_id, comment_id))
                return
        raise HttpError(404, f"comment {comment_id} not found on #{ticket_id}")

    def get_stages(self, run_id: int) -> list:
        return list(self.stages.get(run_id, []))

    def set_tags(self, ticket_id: int, tags: list[str], expected_rev: int | None = None) -> int:
        item = self.items[ticket_id]
        if expected_rev is not None and item["rev"] != expected_rev:
            raise HttpError(412, f"rev mismatch: expected {expected_rev}, actual {item['rev']}")
        item["fields"]["System.Tags"] = "; ".join(tags)
        item["rev"] += 1
        return item["rev"]

    def queue_run(self, pipeline_id: int, parameters: dict, ref: str) -> Run:
        run_id = self._next_run
        self._next_run += 1
        kind = "deploy" if pipeline_id == 1 else "destroy"
        run = Run(
            id=run_id,
            name=f"{kind}-{parameters['appSlug']}-t{parameters['ticketId']}-20261219.1",
            state="inProgress",
            result=None,
            web_url=f"https://dev.azure.com/org/run/{run_id}",
        )
        self.runs[run_id] = (pipeline_id, run)
        self.queued.append((pipeline_id, dict(parameters)))
        return copy.copy(run)

    def get_run(self, pipeline_id: int, run_id: int) -> Run:
        return copy.copy(self.runs[run_id][1])

    def list_runs(self, pipeline_id: int) -> list[Run]:
        return [copy.copy(r) for p, r in self.runs.values() if p == pipeline_id]

    def get_artifact_json(self, build_id: int, artifact: str, file_name: str) -> dict:
        if build_id not in self.artifacts:  # same as the real client: the artifact API answers 404
            raise HttpError(404, f"artifact {artifact} not found in build {build_id}")
        return dict(self.artifacts[build_id])


class FakeLlm:
    """Returns a fixed extraction, or raises to simulate an outage."""

    def __init__(self, result: Extraction | None = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[str] = []

    def extract(self, text: str) -> Extraction:
        self.calls.append(text)
        if self.error:
            raise self.error
        return copy.copy(self.result)
