"""Decision engine: one ticket at a time, from its tags (state) and content.

The ticket's tags are the only state, so the agent can be killed and restarted
at any moment. The set of actions is fixed: comment, set tags, queue the deploy
pipeline, queue the destroy pipeline. Nothing the LLM says can add an action.

States (tag agent:<state>):
  (none) -> waiting-info | waiting-llm | queued | deploying | duplicate
  waiting-info -> (requester answers) -> evaluated again
  waiting-llm -> (LLM recovers or requester gives structured fields) -> evaluated again
  queued -> deploying | duplicate | waiting-info   (when a slot frees up or ticket changes)
  deploying -> deployed          (run succeeded, the agent saw the URLs answer, request unchanged)
            -> deploying         (automatic retry of the same request)
            -> decommissioning   (ticket closed, request changed, or no attempt left: an
                                  undelivered deployment is always destroyed, tag agent:reason-*)
  deployed -> (ticket closed) -> decommissioning
  decommissioning -> decommissioned   (ticket closed)
                  -> failed           (reason "failed": the deployment could not be delivered)
                  -> evaluated again  (reason "superseded": the ticket changed during deployment)
                  -> cleanup-failed   (destroy failed 3 times: resources may still exist)
  cleanup-failed -> (a human comments or edits the ticket) -> decommissioning
  failed -> (requester edits the ticket) -> evaluated again

Every ticket whose app may exist (ACTIVE_STATES) holds a quota slot and its slug,
including tickets that left the agent's query (ignore tag added, moved, retyped).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import re
import statistics
import time
from collections.abc import Callable
from datetime import UTC, datetime

from . import messages
from .config import Config
from .devops import DevOpsClient, Run, build_holders_wiql, build_wiql
from .extract import Extractor, labelled_fields
from .httpclient import HttpClient, HttpError
from .logs import log_decision
from .ticket import Comment, Ticket, html_to_text, parse_ref, redact_personal
from .validate import DeploymentRequest, Extraction, evidence, is_written, validate

log = logging.getLogger(__name__)

# A VM exists, is being created, or may have survived a failed destroy.
ACTIVE_STATES = ("deploying", "deployed", "decommissioning", "cleanup-failed")
MAX_DEPLOY_ATTEMPTS = 2
MAX_DESTROY_ATTEMPTS = 3
# After a successful run, how long the agent waits for the URLs to answer before
# treating the deployment as failed. URLs are never published before they answer.
HEALTH_GRACE_SECONDS = 300
# In AGENT_DATA_DIR: while this file exists, the agent takes no action at all.
PAUSE_FILE = "PAUSE"
URL_RE = re.compile(r"^http://[A-Za-z0-9.-]+(:\d{1,5})?/?$")
# Read back from our own deployment comment after a restart.
_APP_LINE = re.compile(r"Application : (.+?) \(nom technique")
_PREVIOUS_RUN = re.compile(r"tentative précédente a échoué \(run #(\d+)\)")
_SOURCE_LINE = re.compile(r"(?m)^(Application|Région|Équipe) : (« .+)$")
TYPICAL_DURATION_TTL = 600  # seconds between two estimates of a deployment's usual duration


def _read_sources(text: str) -> dict[str, str] | None:
    """The "Lu dans votre ticket" list of one of our deployment comments (plain text)."""
    if "Lu dans votre ticket :" not in text:
        return None
    section = text.split("Lu dans votre ticket :", 1)[1].split("Suivi :", 1)[0]
    return {m.group(1): m.group(2).strip() for m in _SOURCE_LINE.finditer(section)} or None


class Context:
    """What the engine knows about all tickets during one polling cycle.

    tickets: the tickets the agent processes. holders: tickets outside the agent's
    query whose app may still exist; never processed, but they count.
    """

    def __init__(
        self, tickets: list[Ticket], closed_states: set[str] | None = None, holders: list[Ticket] | None = None
    ) -> None:
        self.tickets = tickets
        self._closed = closed_states or set()
        known = {t.id for t in tickets}
        self.holders = [t for t in holders or [] if t.id not in known]

    def is_closed(self, ticket: Ticket) -> bool:
        return ticket.state.lower() in self._closed

    def _everyone(self) -> list[Ticket]:
        return [*self.tickets, *self.holders]

    def active_count(self, exclude: int | None = None) -> int:
        return sum(1 for t in self._everyone() if t.id != exclude and t.agent_state in ACTIVE_STATES)

    def other_with_slug(self, slug: str, ticket_id: int) -> Ticket | None:
        """Another ticket owning or tearing down the same application (older open queued ones win)."""
        for t in sorted(self._everyone(), key=lambda x: x.id):
            if t.id == ticket_id or t.app_slug != slug:
                continue
            if t.agent_state in ACTIVE_STATES:
                return t
            if t.agent_state == "queued" and not self.is_closed(t) and t.id < ticket_id:
                return t
        return None


def check_health(
    api_url: str,
    http: HttpClient,
    *,
    front_url: str | None = None,
    attempts: int = 4,
    delay: float = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    for i in range(attempts):
        try:
            data = http.request("GET", api_url.rstrip("/") + "/health", timeout=5, retries=0).json()
            api_ok = isinstance(data, dict) and data.get("status") == "ok" and data.get("database") == "ok"
            front_ok = True
            if api_ok and front_url:
                resp = http.request(
                    "GET",
                    front_url.rstrip("/") + "/",
                    headers={"Accept": "text/html"},
                    timeout=5,
                    retries=0,
                )
                front_ok = resp.status < 400 and b"<html" in resp.body.lower()
            if api_ok and front_ok:
                return True
        except (HttpError, OSError, ValueError, AttributeError) as exc:
            log.info("health check of %s not ready yet: %s", api_url, exc)
        if i < attempts - 1:
            sleep(delay)
    return False


class Engine:
    def __init__(
        self,
        cfg: Config,
        devops: DevOpsClient,
        extractor: Extractor,
        health: Callable[[str], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.cfg = cfg
        self.devops = devops
        self.extractor = extractor
        self._custom_health = health
        self.health = health or (lambda url: check_health(url, HttpClient(retries=0)))
        self.wiql = build_wiql(cfg.work_item_types, cfg.ignore_tag, cfg.since, cfg.area_path)
        self.holders_wiql = build_holders_wiql(ACTIVE_STATES)
        self._closed = {s.lower() for s in cfg.closed_states}
        self._clock = clock
        self._now = now
        # Live progress comment of each running deployment: run id -> what it shows.
        self._progress: dict[int, dict] = {}
        self._typical: tuple[float, float | None] | None = None  # (computed at, minutes)
        # (rev, comment count) of tickets in a stable state: skipped until they change.
        self._seen: dict[int, tuple[int, int]] = {}
        self._queued_seen: dict[int, tuple[int, int]] = {}
        # In memory only (a restart just starts the wait again):
        self._unhealthy_since: dict[tuple[int, int], float] = {}  # (ticket, run) -> first failed check
        self._request_checks: dict[int, tuple[str, bool]] = {}  # ticket -> (fingerprint, still requested)
        self._reported_holders: set[int] = set()
        self._paused = False
        self._human_tickets: set[int] = set()  # tagged pause-agent when last seen
        self._pause_seen: dict[int, tuple[int, int]] = {}
        self._why_seen: dict[int, int] = {}  # ticket -> comment count when last checked

    def _check_urls_health(self, front_url: str, api_url: str) -> bool:
        if self._custom_health is not None:
            return self._custom_health(api_url)
        return check_health(api_url, HttpClient(retries=0), front_url=front_url)

    @property
    def pause_file(self):
        return self.cfg.data_dir / PAUSE_FILE

    def run_cycle(self) -> dict[str, int]:
        # Global stop switch for a human: while the file exists the agent reads
        # nothing and changes nothing. Deleting it resumes where it stopped.
        if self.pause_file.exists():
            if not self._paused:
                log.warning("agent paused by a human (%s exists): no action until it is removed", self.pause_file)
                self._paused = True
            return {"paused": 1}
        if self._paused:
            log.warning("agent resumed (%s removed)", self.pause_file)
            self._paused = False
        ids = self.devops.query_ids(self.wiql)
        tickets = [Ticket.from_api(w) for w in self.devops.get_work_items(ids)] if ids else []
        known = set(ids)
        held = [i for i in self.devops.query_ids(self.holders_wiql) if i not in known]
        holders = [Ticket.from_api(w) for w in self.devops.get_work_items(held)] if held else []
        ctx = Context(tickets, self._closed, holders)
        new_holders = {t.id for t in ctx.holders} - self._reported_holders
        if new_holders:
            log.warning(
                "tickets %s are outside the agent's query but their apps may exist: they keep their slot and slug",
                sorted(new_holders),
            )
            self._reported_holders |= new_holders
        errors = 0
        for ticket in tickets:
            try:
                self.process(ticket, ctx)
            except Exception:  # one bad ticket never stops the loop
                errors += 1
                log.exception("ticket #%s could not be processed", ticket.id)
        states: dict[str, int] = {}
        for t in tickets:
            key = t.agent_state or "new"
            states[key] = states.get(key, 0) + 1
        return {"tickets": len(tickets), "outside_query": len(ctx.holders), "errors": errors, **states}

    def process(self, t: Ticket, ctx: Context) -> None:
        key = (t.rev, t.comment_count)
        if self._handed_to_human(t, key):
            return
        if t.comment_count and self._why_seen.get(t.id) != t.comment_count:
            self._answer_why(t, ctx)
            self._why_seen[t.id] = t.comment_count
        state = t.agent_state
        closed = ctx.is_closed(t)

        if state == "deploying":
            self.follow_deploy(t, ctx)
            return
        if state == "decommissioning":
            self.follow_destroy(t, ctx)
            return
        if state == "cleanup-failed":
            self.retry_cleanup(t, key)
            return
        if closed:
            if state == "deployed":
                self.decommission(t)
                return
            self._seen[t.id] = key
            return
        if state in ("deployed", "duplicate", "decommissioned"):
            self._seen[t.id] = key
            return
        if state == "queued":
            if self._queued_seen.get(t.id) != key:
                self.load_comments(t)
                if t.fingerprint() != t.last_agent_fingerprint():
                    self.evaluate(t, ctx)
                    if self.cfg.dry_run:
                        self._queued_seen[t.id] = key
                    return
                self._queued_seen[t.id] = key
            if self._still_waiting(t, ctx):
                return
            self.evaluate(t, ctx)
            return
        if state == "waiting-llm":
            if self.extractor.circuit_open and self._seen.get(t.id) == key:
                return
            self.evaluate(t, ctx)
            if self.cfg.dry_run or self.extractor.circuit_open:
                self._seen[t.id] = key
            return

        if self._seen.get(t.id) == key:
            return
        # New ticket, or waiting for information, or failed.
        self.load_comments(t)
        if state in ("waiting-info", "failed") and t.fingerprint() == t.last_agent_fingerprint():
            self._seen[t.id] = key
            return
        self.evaluate(t, ctx)
        if self.cfg.dry_run:
            self._seen[t.id] = key

    def _handed_to_human(self, t: Ticket, key: tuple[int, int]) -> bool:
        """A ticket tagged pause-agent belongs to a human: say so once, then do
        nothing on it (its app keeps its slot). Without the tag, resume."""
        paused = any(tag.lower() == messages.PAUSE_TAG for tag in t.tags)
        if not paused:
            if t.id in self._human_tickets:
                self._human_tickets.discard(t.id)
                self.comment(t, messages.resumed())
                log_decision(t.id, "human-handed-back", state=t.agent_state)
            return False
        if self._pause_seen.get(t.id) == key:
            return True
        self.load_comments(t)
        notices = [c for c in t.agent_comments if messages.PAUSED_NOTICE in c.text]
        last = t.agent_comments[-1] if t.agent_comments else None
        if not notices or last is not notices[-1]:
            self.comment(t, messages.paused())
            log_decision(t.id, "human-took-over", state=t.agent_state)
        self._human_tickets.add(t.id)
        self._pause_seen[t.id] = key
        return True

    def _answer_why(self, t: Ticket, ctx: Context) -> None:
        """Answer every "pourquoi ?" not answered yet, in one comment."""
        self.load_comments(t)
        answered = {
            int(n)
            for c in t.agent_comments
            if messages.ANSWERED_QUESTIONS in c.text
            for n in re.findall(r"\d+", c.text.split(messages.ANSWERED_QUESTIONS, 1)[1].split(")", 1)[0])
        }
        pending = [c.id for c in t.why_questions if c.id and c.id not in answered]
        if not pending:
            return
        self.comment(t, messages.why(self._explain(t, ctx), pending))
        log_decision(t.id, "explain", state=t.agent_state, questions=pending)

    def _last_decision(self, ticket_id: int) -> dict | None:
        path = self.cfg.data_dir / "decisions.jsonl"
        if not path.exists():
            return None
        last = None
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get("ticket") == ticket_id:
                last = entry
        return last

    def _explain(self, t: Ticket, ctx: Context) -> list[str]:
        state, last = t.agent_state, self._last_decision(t.id)
        detail = last or {}
        lines = []
        if state is None:
            lines.append("Je n'ai encore pris aucune décision sur ce ticket : il sera lu au prochain passage.")
        elif state == "waiting-info":
            fields = {"app_name": "le nom de l'application", "region": "la région", "team": "l'équipe"}
            problems = [fields.get(p.split(":")[0], p) for p in detail.get("problems", [])]
            missing = ", ".join(problems) if problems else "une information"
            lines.append(f"J'attends {missing} : sans cela je ne déploie rien.")
            earlier = t.earlier_understanding()
            for field, value in (earlier.values if earlier else {}).items():
                lines.append(f"Déjà compris : {fields.get(field, field)} = {value}")
        elif state == "waiting-llm":
            lines.append(
                "Le service d'analyse IA ne répond pas ; je réessaie automatiquement "
                f"environ toutes les {self._llm_retry_seconds()} secondes."
            )
        elif state == "queued":
            if detail.get("decision") in ("wait-for-duplicate", "wait-for-decommission") and detail.get("of"):
                lines.append(
                    f"La même application est déjà traitée par le ticket #{detail['of']} : j'attends son issue."
                )
            else:
                holders = sorted(x.id for x in ctx._everyone() if x.id != t.id and x.agent_state in ACTIVE_STATES)
                who = ", ".join(f"#{i}" for i in holders) or "d'autres tickets"
                lines.append(
                    f"Les {self.cfg.max_apps} emplacements autorisés (quota de 4 vCPU, soit 2 VM) sont occupés "
                    f"par {who}. Le déploiement démarrera seul dès qu'un de ces tickets sera fermé."
                )
        elif state == "deploying":
            lines.append(
                f"Déploiement en cours : run #{t.run_id}, tentative {max(t.attempt, 1)} sur {MAX_DEPLOY_ATTEMPTS}."
            )
        elif state == "deployed":
            lines.append(
                f"L'application est déployée (run #{t.run_id}) et a passé mes vérifications. "
                "Fermez le ticket pour la supprimer."
            )
        elif state == "duplicate":
            lines.append(
                "Cette application existe déjà pour un autre ticket : je vous ai donné ses adresses "
                "plutôt que de créer une deuxième VM."
            )
        elif state == "failed":
            lines.append(
                "Le déploiement a échoué après toutes les tentatives et ce qui avait été créé a été supprimé. "
                "Modifiez le ticket pour relancer."
            )
        elif state in ("decommissioning", "decommissioned"):
            lines.append(
                "Le ticket a été fermé (ou la demande a changé) : l'application est supprimée pour libérer sa place."
            )
        elif state == "cleanup-failed":
            lines.append("La suppression a échoué plusieurs fois : un humain de l'équipe doit intervenir.")
        if last:
            lines.append(f"Dernière décision enregistrée : {last.get('decision')} ({last.get('ts', '')}).")
        return lines

    def _still_waiting(self, t: Ticket, ctx: Context) -> bool:
        slug = t.app_slug
        other = ctx.other_with_slug(slug, t.id) if slug else None
        if other is not None:
            return not (other.agent_state == "deployed" and not ctx.is_closed(other))
        return ctx.active_count(exclude=t.id) >= self.cfg.max_apps

    def evaluate(self, t: Ticket, ctx: Context, attempt: int = 1, previous: Run | None = None) -> None:
        if ctx.is_closed(t):  # callers never get here; a closed ticket must never be deployed
            log.warning("ticket #%s is closed: not evaluated", t.id)
            return
        self.load_comments(t)
        before = t.agent_state
        ref = t.fingerprint()
        unchanged_since_agent = ref == t.last_agent_fingerprint()
        extraction = self._extract(t)
        result = validate(
            extraction,
            location=self.cfg.azure_location,
            team_name=self.cfg.team_name,
            require_team=self.cfg.require_team,
        )
        common = {"rev": t.rev, "from": before, "source": extraction.source, "ref": ref}

        # Do not demote an already-validated queued/retrying ticket back to waiting-info
        # if the requester hasn't changed it and the LLM is temporarily unavailable.
        req = result.request
        if (
            req is None
            and extraction.llm_failed
            and unchanged_since_agent
            and t.app_slug
            and (before == "queued" or attempt > 1)
        ):
            req = DeploymentRequest(
                app_name=extraction.app_name or t.app_slug,
                app_slug=t.app_slug,
                location=self.cfg.azure_location,
                team=self.cfg.team_name,
            )

        if req is None:
            if extraction.llm_failed and all(p.code == "missing" for p in result.problems):
                if before != "waiting-llm" or not unchanged_since_agent:
                    if not self.set_state(t, "waiting-llm", app=None, run=None, attempt=None):
                        return
                    self.comment(t, messages.llm_unavailable(ref))
                    log_decision(t.id, "wait-for-llm", to="waiting-llm", **common)
                return

            if not self.set_state(t, "waiting-info", app=None, run=None, attempt=None):
                return
            self.comment(t, messages.missing_info(extraction, result.problems, ref, self._sources(t, extraction)))
            log_decision(
                t.id,
                "ask-missing-info",
                to="waiting-info",
                problems=[f"{p.field}:{p.code}" for p in result.problems],
                **common,
            )
            return

        other = ctx.other_with_slug(req.app_slug, t.id)
        if other is not None:
            # Same application as another ticket: hand out its URLs, or wait. Never
            # fall through to a second deployment of the same slug.
            if other.agent_state == "deployed" and not ctx.is_closed(other):
                urls = self._live_urls(other)
                if urls:
                    # Comments first, state second: "duplicate" is never looked at
                    # again, so the URLs must be on the ticket before it is set.
                    if self._ignored(t):
                        return
                    if not t.published_urls():
                        other_url = self.devops.ticket_url(other.id)
                        self.comment(t, messages.duplicate(req.app_name, other.id, other_url, ref))
                        self.comment(t, messages.urls(*urls))
                    if self.set_state(t, "duplicate", app=req.app_slug, run=None, attempt=None):
                        log_decision(t.id, "duplicate", to="duplicate", slug=req.app_slug, of=other.id, **common)
                    return
                log.warning("ticket #%s is deployed but its URLs cannot be found; #%s waits", other.id, t.id)
            if before == "queued" and t.app_slug == req.app_slug and unchanged_since_agent:
                return  # the requester was already told why they wait
            if not self.set_state(t, "queued", app=req.app_slug, run=None, attempt=None):
                return
            other_url = self.devops.ticket_url(other.id)
            tearing_down = other.agent_state in ("decommissioning", "cleanup-failed") or (
                other.agent_state == "deployed" and ctx.is_closed(other)
            )
            if tearing_down:
                self.comment(t, messages.decommission_in_progress(req.app_name, other.id, other_url, ref))
                log_decision(t.id, "wait-for-decommission", to="queued", slug=req.app_slug, of=other.id, **common)
            else:
                self.comment(t, messages.duplicate_in_progress(req.app_name, other.id, other_url, ref))
                log_decision(t.id, "wait-for-duplicate", to="queued", slug=req.app_slug, of=other.id, **common)
            return

        active = ctx.active_count(exclude=t.id)
        if active >= self.cfg.max_apps:
            if before != "queued" or t.app_slug != req.app_slug or not unchanged_since_agent:
                if not self.set_state(t, "queued", app=req.app_slug, run=None, attempt=None):
                    return
                self.comment(t, messages.queued(active, self.cfg.max_apps, ref))
                log_decision(t.id, "queue-capacity-full", to="queued", slug=req.app_slug, active=active, **common)
            return

        if not self.start_deploy(t, req, ref, attempt, previous, self._sources(t, extraction)):
            return
        log_decision(
            t.id,
            "deploy",
            to="deploying",
            slug=req.app_slug,
            region=req.location,
            attempt=attempt,
            run=t.run_id,
            **common,
        )

    def start_deploy(
        self,
        t: Ticket,
        req: DeploymentRequest,
        ref: str,
        attempt: int,
        previous: Run | None,
        sources: dict[str, str] | None = None,
    ) -> bool:
        # Mark first, queue second: after a crash in between, the restart finds
        # the run by its name instead of queueing a second one. "after" records the
        # newest run that already exists, so an earlier attempt's finished run is
        # never mistaken for this one.
        floor = self._newest_run_id(self.cfg.deploy_pipeline_id, t.id)
        if not self.set_state(t, "deploying", app=req.app_slug, run=None, attempt=attempt, after=floor):
            return False
        run = self.devops.queue_run(
            self.cfg.deploy_pipeline_id,
            {
                "appSlug": req.app_slug,
                "appName": req.app_name,
                "location": req.location,
                "ticketId": str(t.id),
                "cleanupOnFailure": "true",
            },
            self.cfg.pipeline_ref,
        )
        if run.id < 0:  # dry run
            return True
        self.set_state(t, "deploying", run=run.id)
        before = (previous.web_url, previous.id) if previous else ("", None)
        checklist = messages.progress([], self._now(), remaining_min=self._typical_minutes())
        html = messages.deploy_started(
            req,
            run.web_url,
            run.id,
            ref,
            attempt,
            previous_url=before[0],
            previous_id=before[1],
            progress=checklist,
            sources=sources,
        )
        comment_id = self.comment(t, html)
        if comment_id:
            self._progress[run.id] = {
                "comment": comment_id,
                "req": req,
                "ref": ref,
                "attempt": attempt,
                "previous": before,
                "sources": sources,
                "html": html,
            }
        return True

    def _handle_failed_deploy(self, t: Ticket, ctx: Context, run: Run, *, allow_retry: bool, why: str = "") -> None:
        closed = ctx.is_closed(t)
        if allow_retry and not closed and t.attempt < MAX_DEPLOY_ATTEMPTS:
            log_decision(t.id, "retry-deploy", run=run.id, attempt=t.attempt + 1, why=why or run.result)
            self.evaluate(t, ctx, attempt=t.attempt + 1, previous=run)
            return
        # No attempt left (or ticket closed). Comment first, state second: the
        # explanation must be on the ticket before the agent stops following it.
        self.load_comments(t)
        if self._ignored(t):
            return
        cleaning = self._can_destroy(t)
        if not closed:
            ref = t.last_agent_fingerprint()
            self.comment(t, messages.failed(run.web_url, run.id, ref, attempts=t.attempt, why=why, cleaning=cleaning))
        if cleaning:
            # Destroy whatever the runs left (a canceled run skips the pipeline's
            # Cleanup stage, and Cleanup itself can fail) before the slot is given back.
            if self.decommission(t, reason=None if closed else "failed"):
                log_decision(
                    t.id, "deploy-failed", to="decommissioning", run=run.id, result=run.result, attempt=t.attempt
                )
        elif self.set_state(t, "failed"):
            log_decision(t.id, "deploy-failed", to="failed", run=run.id, result=run.result, attempt=t.attempt)

    def follow_deploy(self, t: Ticket, ctx: Context) -> None:
        closed = ctx.is_closed(t)
        run_id = t.run_id
        if run_id is None:
            found = self.find_run(self.cfg.deploy_pipeline_id, t.id, after=t.run_floor)
            if found is None:
                if closed:
                    log.warning("ticket #%s closed while marked deploying without a run: not queued again", t.id)
                    if self._can_destroy(t):
                        self.decommission(t)
                    elif self.set_state(t, "failed", run=None, attempt=None):
                        log_decision(t.id, "closed-before-run", to="failed")
                    return
                log.warning("ticket #%s marked deploying without a run: queueing it again", t.id)
                self.evaluate(t, ctx, attempt=max(t.attempt, 1))
                return
            if not self.set_state(t, "deploying", run=found.id):
                return
            run_id = found.id

        run = self.devops.get_run(self.cfg.deploy_pipeline_id, run_id)
        stages = self._show_progress(t, run)
        if not run.completed:
            return  # also when closed: canceling the run would skip its Cleanup stage

        self.load_comments(t)
        if run.result == "succeeded" and t.published_urls():
            # URLs already posted, state not written (crash in between).
            if self.set_state(t, "deployed"):
                log_decision(t.id, "publish-urls", to="deployed", slug=t.app_slug, run=run.id)
            return

        if closed:
            # Closed during the deployment: never retried, never delivered.
            if self._can_destroy(t):
                if self.decommission(t):
                    log_decision(t.id, "closed-during-deploy", to="decommissioning", slug=t.app_slug, run=run.id)
            else:
                log.warning(
                    "ticket #%s closed during deployment of %s but cannot be decommissioned (no destroy pipeline)",
                    t.id,
                    t.app_slug,
                )
                target = "cleanup-failed" if run.result == "succeeded" else "failed"
                if self.set_state(t, target, run=None, attempt=None):
                    log_decision(t.id, "closed-during-deploy", to=target, slug=t.app_slug, run=run.id)
            return
        else:
            still = self._still_requested(t)
            if still is None:
                return  # cannot tell while the LLM is down: decided next cycle
            if not still:
                # The ticket now asks for something else: this app must not be delivered.
                if self._can_destroy(t):
                    if self._ignored(t):
                        return
                    self.comment(t, messages.superseded(t.app_slug, run.web_url, run.id))
                    if self.decommission(t, reason="superseded"):
                        log_decision(t.id, "request-changed", to="decommissioning", slug=t.app_slug, run=run.id)
                else:
                    log.warning("ticket #%s changed but %s cannot be destroyed (no destroy pipeline)", t.id, t.app_slug)
                    self.evaluate(t, ctx)
                return

        if run.result != "succeeded":
            self._handle_failed_deploy(t, ctx, run, allow_retry=(run.result == "failed"))
            return

        try:
            front, api = self._artifact_urls(run.id)
        except (HttpError, ValueError) as exc:
            if isinstance(exc, HttpError) and exc.status != 404:
                raise
            log.error("run %s succeeded without a valid urls.json artifact: %s", run.id, exc)
            self._handle_failed_deploy(t, ctx, run, allow_retry=True, why="adresses introuvables")
            return

        key = (t.id, run.id)
        if not self._check_urls_health(front, api):
            since = self._unhealthy_since.setdefault(key, self._clock())
            waited = self._clock() - since
            if waited < HEALTH_GRACE_SECONDS:
                log.warning(
                    "run %s of ticket #%s succeeded but its URLs do not answer yet: not published", run.id, t.id
                )
                return
            del self._unhealthy_since[key]
            log.error("URLs of run %s (ticket #%s) still unhealthy after %.0fs", run.id, t.id, waited)
            self._handle_failed_deploy(
                t, ctx, run, allow_retry=True, why="l'application ne répond pas correctement (/health)"
            )
            return
        self._unhealthy_since.pop(key, None)
        self.comment(t, messages.urls(front, api))
        self.comment(
            t,
            messages.receipt(
                run.web_url,
                run.id,
                t.last_agent_fingerprint(),
                slug=t.app_slug or "",
                location=self.cfg.azure_location,
                stages=stages,
                ticket_created=t.fields.get("System.CreatedDate"),
                now=self._now(),
            ),
        )
        if self.set_state(t, "deployed"):
            log_decision(t.id, "publish-urls", to="deployed", slug=t.app_slug, run=run.id)

    def _show_progress(self, t: Ticket, run: Run) -> list:
        """Edit the deployment comment with the run's stages; returns the stages.
        Only a display: a failure here never stops or fails the deployment."""
        try:
            stages = self.devops.get_stages(run.id)
        except (HttpError, OSError) as exc:
            log.info("stages of run %s unavailable: %s", run.id, exc)
            return []
        try:
            entry = self._progress.get(run.id) or self._recover_progress(t, run)
            if entry is not None:
                now = self._now()
                remaining = None
                if not run.completed:
                    typical, elapsed = self._typical_minutes(), messages.minutes_between(run.created, now)
                    if typical is not None and elapsed is not None:
                        remaining = typical - elapsed
                checklist = messages.progress(
                    stages, now, remaining_min=remaining, result=run.result if run.completed else None
                )
                url, previous_id = entry["previous"]
                html = messages.deploy_started(
                    entry["req"],
                    run.web_url,
                    run.id,
                    entry["ref"],
                    entry["attempt"],
                    previous_url=url,
                    previous_id=previous_id,
                    progress=checklist,
                    sources=entry.get("sources"),
                )
                if html != entry["html"]:
                    self.devops.update_comment(t.id, entry["comment"], html)
                    entry["html"] = html
                    if not self.devops.dry_run:
                        t.rev_dirty = True
        except (HttpError, OSError) as exc:
            log.warning("progress of run %s on ticket #%s not updated: %s", run.id, t.id, exc)
        if run.completed:
            self._progress.pop(run.id, None)
        return stages

    def _recover_progress(self, t: Ticket, run: Run) -> dict | None:
        """After a restart: find our deployment comment for this run and what it said."""
        self.load_comments(t)
        marker = f"pipeline run #{run.id}"
        for c in reversed(t.agent_comments):
            if not c.id or marker not in c.text:
                continue
            if "déploiement lancé" not in c.text and "Nouvelle tentative" not in c.text:
                continue
            app = _APP_LINE.search(c.text)
            previous = _PREVIOUS_RUN.search(c.text)
            entry = {
                "comment": c.id,
                "req": DeploymentRequest(
                    app_name=app.group(1).strip() if app else (t.app_slug or ""),
                    app_slug=t.app_slug or "",
                    location=self.cfg.azure_location,
                    team=self.cfg.team_name,
                ),
                "ref": parse_ref(c.text),
                "attempt": max(t.attempt, 1),
                "previous": ("", int(previous.group(1)) if previous else None),
                "sources": _read_sources(c.text),
                "html": "",
            }
            self._progress[run.id] = entry
            return entry
        return None

    def _typical_minutes(self) -> float | None:
        """Median duration of the last successful deployments (None without history)."""
        if self._typical and self._clock() - self._typical[0] < TYPICAL_DURATION_TTL:
            return self._typical[1]
        value = None
        try:
            done = [
                r for r in self.devops.list_runs(self.cfg.deploy_pipeline_id) if r.result == "succeeded" and r.finished
            ]
            durations = [messages.minutes_between(r.created, r.finished) for r in sorted(done, key=lambda r: r.id)[-5:]]
            durations = [d for d in durations if d]
            value = statistics.median(durations) if durations else None
        except (HttpError, OSError) as exc:
            log.info("usual deployment duration unavailable: %s", exc)
        self._typical = (self._clock(), value)
        return value

    def _still_requested(self, t: Ticket) -> bool | None:
        """Whether the ticket still asks for the app being deployed (it may have been
        edited during the run). None: cannot tell now (LLM unavailable)."""
        ref = t.fingerprint()
        if ref == t.last_agent_fingerprint():
            return True
        cached = self._request_checks.get(t.id)
        if cached and cached[0] == ref:
            return cached[1]
        extraction = self._extract(t)
        result = validate(
            extraction,
            location=self.cfg.azure_location,
            team_name=self.cfg.team_name,
            require_team=self.cfg.require_team,
        )
        if result.request is None and extraction.llm_failed:
            return None
        if result.request is None and extraction.llm_blocked and extraction.app_name is None:
            # The filter refused the edited text and no "Application : …" line names
            # another app: nothing says the request changed, so keep the deployment.
            log.warning("ticket #%s edited during deployment but unreadable (filtered): kept", t.id)
            self._request_checks[t.id] = (ref, True)
            return True
        still = result.request is not None and result.request.app_slug == t.app_slug
        self._request_checks[t.id] = (ref, still)
        if not still:
            log.warning("ticket #%s changed during the deployment of %s: no longer requested", t.id, t.app_slug)
        return still

    def _extract(self, t: Ticket) -> Extraction:
        """Read the ticket. When the LLM answered but could not read it (filtered,
        unusable answer), fill the fields the rule-based fallback missed with what
        our latest question understood, only if:

        - the text that question answered is unchanged (its réf. still matches);
        - the requester wrote nothing since but "label : value" lines, so no
          sentence the rules cannot read may have corrected a value, and none of
          those lines names the field (an "Application : à confirmer" stays open);
        - the value is still written, as a whole, in the ticket.

        Never during an outage (llm_failed): the ticket waits for the LLM instead.
        A real LLM reading is trusted as is: a null there may be a requester's
        correction."""
        text = redact_personal(t.extraction_text())  # never send contact details to the LLM
        extraction = self.extractor.extract(text)
        if extraction.source == "llm" or extraction.llm_failed:
            return extraction
        earlier = t.earlier_understanding()
        if earlier is None:
            return extraction
        answered: set[str] = set()
        for comment in earlier.later_comments:
            fields = labelled_fields(comment.unquoted_text)
            if fields is None:
                return extraction
            answered |= fields
        kept = {
            field: value
            for field, value in earlier.values.items()
            if field not in answered and getattr(extraction, field) is None and is_written(value, text)
        }
        if not kept:
            return extraction
        log.info("ticket #%s: kept earlier %s", t.id, ", ".join(sorted(kept)))
        return dataclasses.replace(extraction, **kept, source=f"{extraction.source}+memory")

    def _sources(self, t: Ticket, extraction: Extraction) -> dict[str, str]:
        """Label -> where the value was read, for the values that were found."""
        text = t.extraction_text()
        found = {}
        for label, value in (
            ("Application", extraction.app_name),
            ("Région", extraction.region),
            ("Équipe", extraction.team),
        ):
            where = evidence(value, text)
            if where:
                found[label] = where
        return found

    def _llm_retry_seconds(self) -> int:
        """How often a waiting-llm ticket really gets a new LLM call during an outage.
        Each cycle retries it, except while the circuit breaker is open: the first
        cycle after the cooldown then retries, fails and opens the breaker again."""
        poll = max(1, self.cfg.poll_seconds)
        return poll * max(1, math.ceil(self.extractor.cooldown_seconds / poll))

    def _can_destroy(self, t: Ticket) -> bool:
        return bool(t.app_slug) and self.cfg.destroy_pipeline_id is not None

    def decommission(self, t: Ticket, attempt: int = 1, *, reason: str | None = None, retry: bool = False) -> bool:
        """Queue the destroy pipeline for the ticket's app. reason: None (ticket
        closed), "failed" or "superseded" (an undelivered deployment, already
        explained on the ticket by the caller)."""
        slug = t.app_slug
        if not self._can_destroy(t):
            log.warning(
                "ticket #%s closed but cannot be decommissioned (slug=%s, destroy pipeline=%s)",
                t.id,
                slug,
                self.cfg.destroy_pipeline_id,
            )
            self._seen[t.id] = (t.rev, t.comment_count)
            return False
        # Mark first, queue second: symmetric with start_deploy so a crash never queues two destroys.
        floor = self._newest_run_id(self.cfg.destroy_pipeline_id, t.id)
        if not self.set_state(t, "decommissioning", run=None, attempt=attempt, after=floor, reason=reason):
            return False
        run = self.devops.queue_run(
            self.cfg.destroy_pipeline_id, {"appSlug": slug, "ticketId": str(t.id)}, self.cfg.pipeline_ref
        )
        if run.id < 0:  # dry run
            self._seen[t.id] = (t.rev, t.comment_count)
            return True
        self.set_state(t, "decommissioning", run=run.id, attempt=attempt)
        if attempt == 1:
            if retry:
                self.comment(t, messages.cleanup_retry(slug, run.web_url, run.id))
            elif reason is None:
                self.comment(t, messages.decommission_started(slug, run.web_url, run.id))
        log_decision(t.id, "decommission", to="decommissioning", slug=slug, run=run.id, attempt=attempt, reason=reason)
        return True

    def follow_destroy(self, t: Ticket, ctx: Context) -> None:
        slug = t.app_slug or "?"
        reason = t.cleanup_reason
        pipeline = self.cfg.destroy_pipeline_id
        if pipeline is None:
            return
        run_id = t.run_id
        if run_id is None:
            found = self.find_run(pipeline, t.id, after=t.run_floor)
            if found is None:
                self.decommission(t, attempt=max(t.attempt, 1), reason=reason)
                return
            if not self.set_state(t, "decommissioning", run=found.id):
                return
            run_id = found.id
        run = self.devops.get_run(pipeline, run_id)
        if not run.completed:
            return
        if run.result == "succeeded":
            self._after_destroy(t, ctx, slug, reason, run)
        elif t.attempt < MAX_DESTROY_ATTEMPTS:
            self.decommission(t, attempt=t.attempt + 1, reason=reason)
        else:
            # The resources may still exist: keep the slot and the slug, and say so.
            # Comment first: this is how a human learns it. Its ref is the ticket as
            # it is now, so that only a later comment or edit retries the destroy.
            if self._ignored(t):
                return
            self.load_comments(t)
            self.comment(t, messages.decommission_failed(slug, run.web_url, run.id, t.fingerprint()))
            if self.set_state(t, "cleanup-failed", run=None, attempt=None):
                log_decision(t.id, "decommission-failed", to="cleanup-failed", slug=slug, run=run.id, reason=reason)

    def _after_destroy(self, t: Ticket, ctx: Context, slug: str, reason: str | None, run: Run) -> None:
        if reason == "superseded" and not ctx.is_closed(t):
            # The old app is gone: handle the corrected ticket like a new request.
            log_decision(t.id, "superseded-app-destroyed", slug=slug, run=run.id)
            self.evaluate(t, ctx)
            return
        if reason == "failed":
            if self.set_state(t, "failed", run=None, attempt=None):
                self.comment(t, messages.cleanup_done(slug))
                log_decision(t.id, "cleanup-done", to="failed", slug=slug, run=run.id)
            return
        if self.set_state(t, "decommissioned", run=None, attempt=None):
            self.comment(t, messages.decommissioned(slug))
            log_decision(t.id, "decommissioned", to="decommissioned", slug=slug, run=run.id)

    def retry_cleanup(self, t: Ticket, key: tuple[int, int]) -> None:
        """cleanup-failed: destroy again once a human has commented or edited the ticket."""
        if self._seen.get(t.id) == key:
            return
        self.load_comments(t)
        if t.fingerprint() == t.last_agent_fingerprint():
            self._seen[t.id] = key
            return
        log_decision(t.id, "retry-cleanup", slug=t.app_slug, reason=t.cleanup_reason)
        self.decommission(t, reason=t.cleanup_reason, retry=True)

    def _artifact_urls(self, run_id: int) -> tuple[str, str]:
        """URLs published by a deploy run (urls.json artifact); ValueError if malformed."""
        data = self.devops.get_artifact_json(run_id, "urls", "urls.json")
        front = str((data or {}).get("front_url", ""))
        api = str((data or {}).get("api_url", ""))
        if not (URL_RE.match(front) and URL_RE.match(api)):
            raise ValueError(f"run {run_id} published unexpected URLs")
        return front, api

    def _live_urls(self, t: Ticket) -> tuple[str, str] | None:
        """URLs of a deployed ticket: from our comment, else from its run's artifact."""
        self.load_comments(t)
        urls = t.published_urls()
        if urls or t.run_id is None:
            return urls
        try:
            return self._artifact_urls(t.run_id)
        except (HttpError, ValueError) as exc:
            log.warning("URLs of ticket #%s not found in run %s: %s", t.id, t.run_id, exc)
            return None

    def find_run(self, pipeline_id: int, ticket_id: int, after: int | None = None) -> Run | None:
        """Newest run of the pipeline for this ticket, ignoring runs up to `after`."""
        pattern = re.compile(rf"-t{ticket_id}-[0-9.]+\Z")
        runs = [
            r for r in self.devops.list_runs(pipeline_id) if pattern.search(r.name) and (after is None or r.id > after)
        ]
        return max(runs, key=lambda r: r.id) if runs else None

    def _newest_run_id(self, pipeline_id: int, ticket_id: int) -> int | None:
        found = self.find_run(pipeline_id, ticket_id)
        return found.id if found else None

    def load_comments(self, t: Ticket) -> None:
        if t.comments is None:
            agent_ids = {self.devops.identity_id(), *self.cfg.agent_identity_ids}
            t.comments = [Comment.from_api(c, agent_ids=agent_ids) for c in self.devops.get_comments(t.id)]

    def comment(self, t: Ticket, html: str) -> int | None:
        comment_id = self.devops.add_comment(t.id, html)
        if not self.devops.dry_run:
            t.rev_dirty = True
        if t.comments is None:
            t.comments = []
        t.comments.append(Comment(id=comment_id or 0, text=html_to_text(html), created=""))
        return comment_id

    def _ignored(self, t: Ticket) -> bool:
        return bool(self.cfg.ignore_tag) and any(tag.lower() == self.cfg.ignore_tag.lower() for tag in t.tags)

    def _refresh_ticket_meta(self, t: Ticket) -> bool:
        items = self.devops.get_work_items([t.id])
        if not items:
            return False
        fresh = Ticket.from_api(items[0])
        t.rev = fresh.rev
        t.state = fresh.state
        t.tags = fresh.tags
        t.comment_count = fresh.comment_count
        t.rev_dirty = False
        return True

    def set_state(self, t: Ticket, state: str, **extra: object) -> bool:
        if self.devops.dry_run:
            tags = t.with_agent_tags(state, **extra)
            self.devops.set_tags(t.id, tags, expected_rev=t.rev)
            t.tags = tags
            return True

        if t.rev_dirty and not self._refresh_ticket_meta(t):
            return False
        if self._ignored(t):
            log.info("ticket #%s has ignore tag '%s', skipping state update", t.id, self.cfg.ignore_tag)
            return False

        tags = t.with_agent_tags(state, **extra)
        try:
            new_rev = self.devops.set_tags(t.id, tags, expected_rev=t.rev)
        except HttpError as exc:
            if exc.status not in (400, 409, 412):
                raise
            log.info("concurrent edit on ticket #%s (HTTP %d), refreshing tags and retrying", t.id, exc.status)
            if not self._refresh_ticket_meta(t) or self._ignored(t):
                return False
            tags = t.with_agent_tags(state, **extra)
            new_rev = self.devops.set_tags(t.id, tags, expected_rev=t.rev)

        t.tags = tags
        if new_rev is not None:
            t.rev = new_rev
            t.rev_dirty = False
        else:
            t.rev_dirty = True
        return True
