"""Ticket model: what the agent reads from a work item, and its state tags."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser

# Every comment written by the agent carries this marker (transparency, and it
# lets the agent tell its own comments from the requester's).
AGENT_MARK = "[agent-ia-golden]"

STATE_PREFIX = "agent:"
STATES = (
    "waiting-info",
    "waiting-llm",
    "queued",
    "deploying",
    "deployed",
    "failed",
    "duplicate",
    "decommissioning",
    "decommissioned",
    "cleanup-failed",  # destroy failed: the app's resources may still exist
)

# Why a ticket is being decommissioned (tag agent:reason-<why>), when not because it was closed.
REASONS = ("failed", "superseded")

_RUN_TAG = re.compile(r"^agent:run-(\d+)$")
_APP_TAG = re.compile(r"^agent:app-([a-z0-9-]+)$")
_ATTEMPT_TAG = re.compile(r"^agent:attempt-(\d+)$")
_AFTER_TAG = re.compile(r"^agent:after-(\d+)$")
_REASON_TAG = re.compile(r"^agent:reason-([a-z]+)$")
_WHY = re.compile(r"(?i)^\W*(pourquoi|why)\W*$")
_REF = re.compile(r"r[ée]f\.\s*([0-9a-f]{12})")
_URL_LINES = re.compile(r"^\s*FRONT_URL=(\S+)\s*\n\s*API_URL=(\S+)", re.MULTILINE)
_URL_ONLY_COMMENT = re.compile(r"^\s*FRONT_URL=(\S+)\s*\n\s*API_URL=(\S+)\s*$")

# Fields sent to the extraction, besides custom fields (Custom.*).
TEXT_FIELDS = (
    "System.Title",
    "System.Description",
    "Microsoft.VSTS.TCM.ReproSteps",
    "Microsoft.VSTS.Common.AcceptanceCriteria",
)
MAX_TEXT = 6000
_CUT = "\n\n[…]\n\n"
# Stands for a comment that only quotes earlier text: the quote (often our own
# question, which names the allowed region) is never read as the requester's answer.
QUOTE_ONLY = "[citation sans texte ajouté]"
# Headings and labels of our "missing information" comment (messages.missing_info).
_UNDERSTOOD_HEADER = "Ce que j'ai compris"
_MISSING_HEADER = "Ce qu'il manque"
_UNDERSTOOD_LABELS = {"app_name": "Application", "region": "Région", "team": "Équipe"}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class _TextExtractor(HTMLParser):
    BLOCKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "pre", "ul", "ol", "table", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.segments: list[tuple[int, str]] = []
        self._quote_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKS:
            self.segments.append((self._quote_depth, "\n"))
        if tag == "blockquote":
            self._quote_depth += 1

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self._quote_depth = max(0, self._quote_depth - 1)
        if tag in self.BLOCKS:
            self.segments.append((self._quote_depth, "\n"))

    def handle_data(self, data):
        self.segments.append((self._quote_depth, data))


def _normalize_lines(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.replace("\xa0", " ").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()

    raw_lines: list[str] = []
    current_chars: list[str] = []
    current_quoted = False
    for depth, chunk in parser.segments:
        chunk = unescape(chunk)
        parts = chunk.split("\n")
        for idx, part in enumerate(parts):
            if part:
                current_chars.append(part)
                if depth > 0:
                    current_quoted = True
            if idx < len(parts) - 1:
                line = "".join(current_chars)
                if current_quoted and line.strip():
                    line = f"> {line.lstrip()}"
                raw_lines.append(line)
                current_chars = []
                current_quoted = False
    if current_chars:
        line = "".join(current_chars)
        if current_quoted and line.strip():
            line = f"> {line.lstrip()}"
        raw_lines.append(line)

    return _normalize_lines("\n".join(raw_lines))


def parse_ref(text: str) -> str | None:
    """The ticket-content reference ("réf. <hash>") one of our comments answers.

    The last one: ours is in the footer, and the body may quote the ticket, which
    can hold another réf. (another agent's comment, a pasted message)."""
    refs = _REF.findall(text)
    return refs[-1] if refs else None


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# French numbers (06 12 34 56 78, +33 6 12 34 56 78) and other international ones (+44 20 7946 0958).
_PHONE = re.compile(
    r"(?<![\w.])(?:(?:\+|00)\d{1,3}[ .-]?\(?\d\)?(?:[ .-]?\d{2,4}){3,4}|0\d(?:[ .-]?\d{2}){4})(?![\w.])"
)


def redact_personal(text: str) -> str:
    """Removes e-mail addresses and phone numbers: the LLM only needs the
    application, the region and the team (data minimization)."""
    return _PHONE.sub("[téléphone retiré]", _EMAIL.sub("[e-mail retiré]", text))


@dataclass
class Comment:
    id: int
    text: str  # plain text
    created: str
    # Written with the agent's own Azure DevOps identity. Anyone can type our
    # mark or a FRONT_URL block, so text alone never makes a comment ours.
    by_agent_identity: bool = True

    @property
    def is_agent(self) -> bool:
        if not self.by_agent_identity:
            return False
        if _URL_ONLY_COMMENT.match(self.text):
            return True
        non_empty = [line.strip() for line in self.text.splitlines() if line.strip()]
        if not non_empty:
            return False
        last = non_empty[-1]
        return not last.startswith(">") and AGENT_MARK in last

    @property
    def is_why(self) -> bool:
        """A requester asking the agent to explain itself ("pourquoi ?"): a
        question to the agent, not part of the request."""
        return not self.is_agent and bool(_WHY.match(self.unquoted_text))

    @property
    def unquoted_text(self) -> str:
        """Comment text without quoted lines (e.g. when the requester quotes our question).

        Empty when the comment is nothing but a quote."""
        lines = [line for line in self.text.splitlines() if not line.lstrip().startswith(">")]
        return "\n".join(lines).strip()

    @classmethod
    def from_api(cls, data: dict, agent_ids: Collection[str] | None = None) -> Comment:
        """agent_ids: identity ids the agent posts with (the PAT's own, plus any
        configured in AGENT_IDENTITY_IDS). The engine always passes them; None
        (text-only check) is for offline tools and tests."""
        raw = data.get("text", "") or ""
        if str(data.get("format", "")).lower() == "markdown":
            text = _normalize_lines(raw)
        else:
            text = html_to_text(raw)
        by_agent = True
        if agent_ids is not None:
            author = str((data.get("createdBy") or {}).get("id") or "").lower()
            by_agent = bool(author) and author in {i.lower() for i in agent_ids}
        return cls(
            id=int(data.get("id", 0)), text=text, created=data.get("createdDate", ""), by_agent_identity=by_agent
        )


@dataclass
class EarlierUnderstanding:
    """What our latest "missing information" question understood (Ticket.earlier_understanding)."""

    values: dict[str, str]  # field -> value, only those it found
    later_comments: list[Comment]  # the requester's comments posted after it


@dataclass
class Ticket:
    id: int
    rev: int
    type: str
    state: str
    title: str
    tags: list[str]
    fields: dict
    comment_count: int = 0
    comments: list[Comment] | None = None  # loaded on demand
    rev_dirty: bool = False  # set when a comment or mutation invalidated rev

    @classmethod
    def from_api(cls, data: dict) -> Ticket:
        f = data.get("fields", {})
        raw_tags = f.get("System.Tags") or ""
        return cls(
            id=int(data["id"]),
            rev=int(data.get("rev", f.get("System.Rev", 0))),
            type=f.get("System.WorkItemType", ""),
            state=f.get("System.State", ""),
            title=f.get("System.Title", ""),
            tags=[t.strip() for t in raw_tags.split(";") if t.strip()],
            fields=f,
            comment_count=int(f.get("System.CommentCount", 0) or 0),
        )

    @property
    def agent_state(self) -> str | None:
        for tag in self.tags:
            low = tag.lower()
            if low.startswith(STATE_PREFIX) and low[len(STATE_PREFIX) :] in STATES:
                return low[len(STATE_PREFIX) :]
        return None

    def _match(self, pattern: re.Pattern) -> str | None:
        for tag in self.tags:
            m = pattern.match(tag.lower())
            if m:
                return m.group(1)
        return None

    @property
    def run_id(self) -> int | None:
        value = self._match(_RUN_TAG)
        return int(value) if value else None

    @property
    def app_slug(self) -> str | None:
        return self._match(_APP_TAG)

    @property
    def attempt(self) -> int:
        value = self._match(_ATTEMPT_TAG)
        return int(value) if value else 0

    @property
    def cleanup_reason(self) -> str | None:
        """Why the app is being destroyed: "failed", "superseded", or None (ticket closed)."""
        value = self._match(_REASON_TAG)
        return value if value in REASONS else None

    @property
    def run_floor(self) -> int | None:
        """Newest run of this ticket that existed before the pending run was queued."""
        value = self._match(_AFTER_TAG)
        return int(value) if value else None

    def with_agent_tags(self, state: str, **extra: object) -> list[str]:
        """Tags of the ticket with the agent's tags replaced.

        extra: run=<id>, app=<slug>, attempt=<n>, after=<run id>, reason=<why>; a
        value of None removes the tag, an omitted key keeps the current tag. "after"
        only means something while a run is being queued, so it is dropped once a
        run is set or the ticket leaves deploying/decommissioning. "reason" only
        means something while the app is being (or failed to be) destroyed.
        """
        current = {
            "run": self.run_id,
            "app": self.app_slug,
            "attempt": self.attempt or None,
            "after": self.run_floor,
            "reason": self.cleanup_reason,
        }
        current.update(extra)
        if current["run"] is not None or state not in ("deploying", "decommissioning"):
            current["after"] = None
        if state not in ("decommissioning", "cleanup-failed"):
            current["reason"] = None
        tags = [t for t in self.tags if not t.lower().startswith(STATE_PREFIX)]
        tags.append(f"{STATE_PREFIX}{state}")
        for key in ("app", "run", "attempt", "after", "reason"):
            if current.get(key) not in (None, ""):
                tags.append(f"{STATE_PREFIX}{key}-{current[key]}")
        return tags

    @property
    def human_comments(self) -> list[Comment]:
        """The requester's comments that belong to the request (questions to the
        agent such as "pourquoi ?" are left out, so asking never changes it)."""
        return [c for c in (self.comments or []) if not c.is_agent and not c.is_why]

    @property
    def why_questions(self) -> list[Comment]:
        return [c for c in (self.comments or []) if c.is_why]

    @property
    def agent_comments(self) -> list[Comment]:
        return [c for c in (self.comments or []) if c.is_agent]

    def _full_text(self, human_comments: list[Comment] | None = None) -> str:
        """Ticket text and the requester's comments only (all of them by default).

        No names, e-mails, dates or other fields (data minimization).
        """
        if human_comments is None:
            human_comments = self.human_comments
        parts = [f"Titre : {self.title}"]
        for name in TEXT_FIELDS[1:]:
            text = html_to_text(self.fields.get(name))
            if text:
                parts.append(text)
        for name, value in sorted(self.fields.items()):
            if name.startswith("Custom.") and isinstance(value, (str, int, float)) and str(value).strip():
                label = name.split(".", 1)[1]
                parts.append(f"{label} : {html_to_text(str(value))}")
        for i, comment in enumerate(human_comments, start=1):
            parts.append(f"Commentaire {i} : {comment.unquoted_text or QUOTE_ONLY}")
        return "\n\n".join(parts)

    def extraction_text(self) -> str:
        """What is sent to the extractor, at most MAX_TEXT characters.

        A long ticket keeps its beginning (title, description) and its end (the
        latest comments, which may correct earlier values); the middle is cut.
        """
        text = self._full_text()
        if len(text) <= MAX_TEXT:
            return text
        keep = (MAX_TEXT - len(_CUT)) // 2
        return text[:keep] + _CUT + text[-keep:]

    def fingerprint(self) -> str:
        """Changes only when the requester changes the ticket or adds a comment.

        Computed on the full text, so a new comment on a long ticket is never missed.
        """
        return _digest(self._full_text())

    def earlier_understanding(self) -> EarlierUnderstanding | None:
        """What our latest "missing information" question listed under "Ce que j'ai
        compris", and the requester's comments posted after it.

        Lets the agent keep what it already read when a later reading fails (for
        example when the LLM endpoint refuses the ticket). Only the latest question
        counts: "non trouvé" there means missing, even if an older question had a
        value, and a value cut for display ("…") is left out.

        None when there is no such question, or when the text it answered (title,
        fields, the comments before it) has changed since: its réf. no longer
        matches, so what it understood may no longer be what the ticket says.
        """
        comments = self.comments or []
        questions = [i for i, c in enumerate(comments) if c.is_agent and _UNDERSTOOD_HEADER in c.text]
        if not questions:
            return None
        index = questions[-1]
        question = comments[index]
        ref = parse_ref(question.text)
        # The same comments as the fingerprint: those that belong to the request.
        request = {id(c) for c in self.human_comments}
        answered = [c for c in comments[:index] if id(c) in request]
        if not ref or _digest(self._full_text(answered)) != ref:
            return None

        values: dict[str, str] = {}
        section = question.text.split(_UNDERSTOOD_HEADER, 1)[1].split(_MISSING_HEADER, 1)[0]
        for field, label in _UNDERSTOOD_LABELS.items():
            m = re.search(rf"(?m)^\s*{label}\s*:\s*(.+?)\s*$", section)
            value = m.group(1).strip() if m else ""
            if value and value.lower() != "non trouvé" and not value.endswith("…"):
                values[field] = value
        later = [c for c in comments[index + 1 :] if id(c) in request]
        return EarlierUnderstanding(values, later)

    def last_agent_fingerprint(self) -> str | None:
        for comment in reversed(self.agent_comments):
            ref = parse_ref(comment.text)
            if ref:
                return ref
        return None

    def published_urls(self) -> tuple[str, str] | None:
        for comment in reversed(self.agent_comments):
            m = _URL_LINES.match(comment.text)
            if m:
                return m.group(1), m.group(2)
        return None
