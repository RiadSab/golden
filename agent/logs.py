"""JSON-lines logging to stdout and files, with secret redaction.

Two streams:
  agent.log       everything the agent does (rotated)
  decisions.jsonl one line per decision taken on a ticket (audit trail)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import sys
from datetime import UTC, datetime
from pathlib import Path

DECISIONS_LOGGER = "agent.decisions"


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        text = text.replace(secret, "***")
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            text = text.replace(escaped, "***")
    return text


class RedactingFilter(logging.Filter):
    """Replaces any known secret value by *** in the final message."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s and len(s) >= 6)

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            record.msg, record.args = _redact_text(record.getMessage(), self._secrets), None
        return True


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s and len(s) >= 6)

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "data", None)
        if isinstance(extra, dict):
            entry.update(extra)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        line = json.dumps(entry, ensure_ascii=False, default=str)
        return _redact_text(line, self._secrets) if self._secrets else line


def setup_logging(level: str, data_dir: Path, secrets: tuple[str, ...] = ()) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    formatter = JsonFormatter(secrets)
    redactor = RedactingFilter(secrets)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    console = logging.StreamHandler(sys.stdout)
    file_handler = logging.handlers.RotatingFileHandler(
        data_dir / "agent.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    for handler in (console, file_handler):
        handler.setFormatter(formatter)
        handler.addFilter(redactor)
        root.addHandler(handler)

    decisions = logging.getLogger(DECISIONS_LOGGER)
    decisions.handlers.clear()
    decision_file = logging.FileHandler(data_dir / "decisions.jsonl", encoding="utf-8")
    decision_file.setFormatter(formatter)
    decision_file.addFilter(redactor)
    decisions.addHandler(decision_file)
    decisions.propagate = True  # also visible on stdout

    # Never let the standard library log full URLs with credentials.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def log_decision(ticket_id: int, decision: str, **data: object) -> None:
    logging.getLogger(DECISIONS_LOGGER).info(
        decision, extra={"data": {"ticket": ticket_id, "decision": decision, **data}}
    )
