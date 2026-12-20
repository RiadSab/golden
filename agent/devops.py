"""Azure DevOps REST client: Boards (work items, comments, tags) and Pipelines.

Only the calls the agent needs. Every write goes through here, so dry-run mode
is a single switch.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import urllib.parse
import zipfile
from dataclasses import dataclass

from .httpclient import HttpClient, HttpError

log = logging.getLogger(__name__)

API = "api-version=7.1"
COMMENTS_API = "api-version=7.1-preview.4"


@dataclass
class Run:
    id: int
    name: str
    state: str  # inProgress | completed | canceling | unknown
    result: str | None  # succeeded | failed | canceled | None while running
    web_url: str
    created: str = ""
    finished: str = ""

    @property
    def completed(self) -> bool:
        return self.state == "completed"


@dataclass
class Stage:
    """One stage of a pipeline run, from the build timeline."""

    name: str  # identifier in the YAML (Validate, Infra...)
    label: str  # displayName
    state: str  # pending | inProgress | completed
    result: str | None  # succeeded | failed | skipped | canceled | None while running
    start: str | None  # ISO times, None until the stage starts / ends
    finish: str | None
    order: int = 0


@dataclass
class PoolAgent:
    """One self-hosted runner registered in an Azure Pipelines agent pool."""

    id: int
    name: str
    status: str  # online | offline
    enabled: bool
    busy: bool = False
    version: str = ""

    @property
    def online(self) -> bool:
        return self.enabled and self.status.lower() == "online"


def _quote_wiql(value: str) -> str:
    return value.replace("'", "''")


def build_wiql(
    work_item_types: tuple[str, ...] = (),
    ignore_tag: str | None = None,
    since: str | None = None,
    area_path: str | None = None,
) -> str:
    """WIQL selecting the tickets the agent is responsible for."""
    clauses = ["[System.TeamProject] = @project"]
    if work_item_types:
        types = ", ".join(f"'{_quote_wiql(t)}'" for t in work_item_types)
        clauses.append(f"[System.WorkItemType] IN ({types})")
    if ignore_tag:
        clauses.append(f"NOT [System.Tags] CONTAINS '{_quote_wiql(ignore_tag)}'")
    if since:
        clauses.append(f"[System.CreatedDate] >= '{_quote_wiql(since)}'")
    if area_path:
        clauses.append(f"[System.AreaPath] UNDER '{_quote_wiql(area_path)}'")
    return "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses) + " ORDER BY [System.Id] ASC"


def build_holders_wiql(states: tuple[str, ...]) -> str:
    """WIQL selecting every ticket of the project tagged with one of these agent states.

    Deliberately ignores the filters of build_wiql (ignore tag, type, area, date):
    a ticket that left the agent's query still owns its app and its quota slot.
    """
    tags = " OR ".join(f"[System.Tags] CONTAINS '{_quote_wiql('agent:' + s)}'" for s in states)
    return (
        f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project AND ({tags}) ORDER BY [System.Id] ASC"
    )


class DevOpsClient:
    def __init__(
        self, org_url: str, project: str, pat: str, http: HttpClient | None = None, dry_run: bool = False
    ) -> None:
        self.org_url = org_url.rstrip("/")
        self.project = project
        self._base = f"{self.org_url}/{urllib.parse.quote(project)}"
        token = base64.b64encode(f":{pat}".encode()).decode()
        self._auth = {"Authorization": f"Basic {token}"}
        self._http = http or HttpClient()
        self.dry_run = dry_run
        self._identity_id: str | None = None

    def _get(self, url: str):
        return self._http.request("GET", url, headers=self._auth).json()

    def _send(self, method: str, url: str, body, content_type: str = "application/json", retries: int | None = None):
        return self._http.request(
            method, url, headers=self._auth, json_body=body, content_type=content_type, retries=retries
        ).json()

    def ticket_url(self, ticket_id: int) -> str:
        return f"{self._base}/_workitems/edit/{ticket_id}"

    def _authenticated_user(self) -> dict:
        data = self._get(f"{self.org_url}/_apis/connectionData")
        return (data or {}).get("authenticatedUser") or {}

    def whoami(self) -> str:
        user = self._authenticated_user()
        return user.get("providerDisplayName") or user.get("id", "?")

    def identity_id(self) -> str:
        """Id of the identity behind the PAT, as found in a comment's createdBy.id (cached)."""
        if self._identity_id is None:
            identity = str(self._authenticated_user().get("id") or "")
            if not identity:
                raise HttpError(0, "connectionData returned no authenticated user id")
            self._identity_id = identity
        return self._identity_id

    def query_ids(self, wiql: str, top: int | None = None) -> list[int]:
        top_param = f"&$top={top}" if top is not None else ""
        data = self._send("POST", f"{self._base}/_apis/wit/wiql?{API}{top_param}", {"query": wiql})
        return [int(item["id"]) for item in data.get("workItems", [])]

    def get_work_items(self, ids: list[int]) -> list[dict]:
        items: list[dict] = []
        for start in range(0, len(ids), 200):
            chunk = ",".join(str(i) for i in ids[start : start + 200])
            data = self._get(f"{self._base}/_apis/wit/workitems?ids={chunk}&errorPolicy=omit&{API}")
            items.extend(i for i in data.get("value", []) if i)
        return items

    def get_comments(self, ticket_id: int) -> list[dict]:
        comments: list[dict] = []
        token: str | None = None
        for _ in range(10):  # up to 2,000 comments
            extra = f"&continuationToken={urllib.parse.quote(token)}" if token else ""
            url = f"{self._base}/_apis/wit/workItems/{ticket_id}/comments?$top=200&order=asc{extra}&{COMMENTS_API}"
            data = self._get(url)
            comments.extend(data.get("comments", []))
            token = data.get("continuationToken") or None
            if not token:
                break
        return comments

    def add_comment(self, ticket_id: int, html: str) -> int | None:
        """Posts a comment; returns its id (None in dry run or if the answer has none)."""
        if self.dry_run:
            log.info("dry-run: comment on #%s skipped", ticket_id)
            return None
        # Retried like other calls: at worst a comment appears twice, while a lost
        # one can leave a requester without an answer (duplicate, failed).
        data = self._send(
            "POST", f"{self._base}/_apis/wit/workItems/{ticket_id}/comments?{COMMENTS_API}", {"text": html}
        )
        return int(data["id"]) if isinstance(data, dict) and isinstance(data.get("id"), int) else None

    def update_comment(self, ticket_id: int, comment_id: int, html: str) -> None:
        """Replaces the text of one of our comments (the live progress of a deployment)."""
        if self.dry_run:
            log.info("dry-run: update of comment %s on #%s skipped", comment_id, ticket_id)
            return
        self._send(
            "PATCH",
            f"{self._base}/_apis/wit/workItems/{ticket_id}/comments/{comment_id}?{COMMENTS_API}",
            {"text": html},
        )

    def set_tags(self, ticket_id: int, tags: list[str], expected_rev: int | None = None) -> int | None:
        """Replace the tag list. With expected_rev, fails if someone edited the ticket meanwhile."""
        if self.dry_run:
            log.info("dry-run: tags of #%s would become %s", ticket_id, tags)
            return expected_rev
        ops = []
        if expected_rev is not None:
            ops.append({"op": "test", "path": "/rev", "value": expected_rev})
        # "replace", not "add": Azure DevOps merges an "add" into the existing tags, so
        # old agent:<state> tags piled up (checked live on a test ticket on 2026-12-20).
        ops.append({"op": "replace", "path": "/fields/System.Tags", "value": "; ".join(tags)})
        data = self._send(
            "PATCH",
            f"{self._base}/_apis/wit/workitems/{ticket_id}?{API}",
            ops,
            content_type="application/json-patch+json",
        )
        return int(data["rev"]) if isinstance(data, dict) and "rev" in data else None

    def queue_run(self, pipeline_id: int, parameters: dict[str, str], ref: str) -> Run:
        if self.dry_run:
            log.info("dry-run: pipeline %s not queued (parameters %s)", pipeline_id, parameters)
            return Run(id=-1, name="dry-run", state="completed", result="canceled", web_url="")
        body = {
            "resources": {"repositories": {"self": {"refName": ref}}},
            "templateParameters": {k: str(v) for k, v in parameters.items()},
        }
        # No automatic retry: a timeout may hide a run that was queued, and a second
        # one would deploy the same app twice. After a failure the ticket stays
        # marked, and the engine finds the run by its name (find_run) next cycle.
        return self._run(self._send("POST", f"{self._base}/_apis/pipelines/{pipeline_id}/runs?{API}", body, retries=0))

    def get_run(self, pipeline_id: int, run_id: int) -> Run:
        return self._run(self._get(f"{self._base}/_apis/pipelines/{pipeline_id}/runs/{run_id}?{API}"))

    def get_stages(self, run_id: int) -> list[Stage]:
        """Stages of a run in pipeline order (a run id is also its build id)."""
        data = self._get(f"{self._base}/_apis/build/builds/{run_id}/timeline?{API}")
        stages = [
            Stage(
                name=r.get("identifier") or r.get("name", ""),
                label=r.get("name", ""),
                state=r.get("state", "pending"),
                result=r.get("result"),
                start=r.get("startTime"),
                finish=r.get("finishTime"),
                order=int(r.get("order") or 0),
            )
            for r in (data or {}).get("records") or []
            if r.get("type") == "Stage"
        ]
        return sorted(stages, key=lambda s: s.order)

    def list_runs(self, pipeline_id: int) -> list[Run]:
        data = self._get(f"{self._base}/_apis/pipelines/{pipeline_id}/runs?{API}")
        return [self._run(r) for r in data.get("value", [])]

    def get_pipeline(self, pipeline_id: int) -> dict:
        return self._get(f"{self._base}/_apis/pipelines/{pipeline_id}?{API}") or {}

    def get_variable_groups(self, group_name: str) -> list[dict]:
        quoted = urllib.parse.quote(group_name)
        data = self._get(f"{self._base}/_apis/distributedtask/variablegroups?groupName={quoted}&{API}")
        return [g for g in ((data or {}).get("value") or []) if str(g.get("name") or "").lower() == group_name.lower()]

    def list_pool_agents(self, pool_name: str) -> list[PoolAgent]:
        """Self-hosted runners registered in pool_name (with online/offline and busy state)."""
        quoted = urllib.parse.quote(pool_name)
        pool_id: int | None = None
        try:
            pools = (self._get(f"{self.org_url}/_apis/distributedtask/pools?poolName={quoted}&{API}") or {}).get(
                "value"
            ) or []
            for p in pools:
                if str(p.get("name") or "").lower() == pool_name.lower():
                    pool_id = int(p["id"])
                    break
        except HttpError as exc:
            if exc.status not in (401, 403):
                raise
        if pool_id is None:
            queues = (self._get(f"{self._base}/_apis/distributedtask/queues?queueName={quoted}&{API}") or {}).get(
                "value"
            ) or []
            for q in queues:
                if str(q.get("name") or "").lower() == pool_name.lower() and (q.get("pool") or {}).get("id"):
                    pool_id = int(q["pool"]["id"])
                    break
        if pool_id is None:
            raise HttpError(404, f"agent pool {pool_name!r} not found")
        raw = self._get(
            f"{self.org_url}/_apis/distributedtask/pools/{pool_id}/agents?includeAssignedRequest=true&{API}"
        )
        agents = [
            PoolAgent(
                id=int(a["id"]),
                name=str(a.get("name") or f"agent-{a['id']}"),
                status=str(a.get("status") or "offline"),
                enabled=bool(a.get("enabled", True)),
                busy=bool(a.get("assignedRequest")),
                version=str(a.get("version") or ""),
            )
            for a in ((raw or {}).get("value") or [])
            if isinstance(a, dict) and "id" in a
        ]
        return sorted(agents, key=lambda a: a.name.lower())

    def get_artifact_json(self, build_id: int, artifact: str, file_name: str) -> dict:
        meta = self._get(f"{self._base}/_apis/build/builds/{build_id}/artifacts?artifactName={artifact}&{API}")
        url = meta["resource"]["downloadUrl"]
        resp = self._http.request("GET", url, headers={**self._auth, "Accept": "application/zip"})
        with zipfile.ZipFile(io.BytesIO(resp.body)) as archive:
            for name in archive.namelist():
                if name.endswith("/" + file_name) or name == file_name:
                    return json.loads(archive.read(name).decode("utf-8"))
        raise HttpError(404, f"{file_name} not found in artifact {artifact} of build {build_id}")

    @staticmethod
    def _run(data: dict) -> Run:
        return Run(
            id=int(data["id"]),
            name=data.get("name", ""),
            state=data.get("state", "unknown"),
            result=data.get("result"),
            web_url=data.get("_links", {}).get("web", {}).get("href", ""),
            created=data.get("createdDate", ""),
            finished=data.get("finishedDate") or "",
        )
