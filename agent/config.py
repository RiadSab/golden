"""Configuration, read from the environment and an optional local .env file.

Secrets (PAT, LLM key) never appear in repr() or in logs.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    """Raised when a required setting is missing or invalid."""


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Ignores blanks and comments, strips matching quotes."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in value.split(",") if v.strip())


def _bool(value: str, name: str) -> bool:
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off", ""):
        return False
    raise ConfigError(f"{name} must be true or false")


def _int(value: str, name: str, minimum: int | None = None) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if minimum is not None and number < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return number


@dataclass(frozen=True)
class Config:
    # Azure DevOps
    org_url: str
    project: str
    pat: str = field(repr=False)
    deploy_pipeline_id: int = 0
    destroy_pipeline_id: int | None = None
    pipeline_ref: str = "refs/heads/main"

    # Ticket selection
    work_item_types: tuple[str, ...] = ()
    ignore_tag: str = "interne"
    since: str | None = None
    area_path: str | None = None
    closed_states: tuple[str, ...] = ("Closed", "Done", "Removed")
    # Other identities whose signed comments are ours (e.g. a backup machine's PAT owner).
    agent_identity_ids: tuple[str, ...] = ()

    # Rules
    team_name: str = "golden"
    azure_location: str = "swedencentral"
    max_apps: int = 2
    require_team: bool = True

    # LLM
    llm_base_url: str | None = None
    llm_api_key: str | None = field(default=None, repr=False)
    llm_model: str = "DeepSeek-V4-Flash"
    llm_auth_style: str = "bearer"
    llm_api_version: str | None = None
    llm_json_mode: bool = True
    llm_timeout: int = 30

    # Service
    poll_seconds: int = 30
    log_level: str = "INFO"
    data_dir: Path = Path("./agent-data")
    dry_run: bool = False

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key)

    @property
    def secrets(self) -> tuple[str, ...]:
        """Values that must never be written anywhere (used by the log filter)."""
        values = [s for s in (self.pat, self.llm_api_key) if s]
        if self.pat:
            values.append(base64.b64encode(f":{self.pat}".encode()).decode())
        return tuple(values)


def load_config(env: dict[str, str] | None = None, dotenv_path: str | Path | None = ".env") -> Config:
    """Build the configuration. Real environment variables win over the .env file."""
    values: dict[str, str] = {}
    if dotenv_path is not None and Path(dotenv_path).is_file():
        values.update(parse_dotenv(Path(dotenv_path).read_text(encoding="utf-8")))
    values.update(os.environ if env is None else env)

    def get(name: str, default: str = "") -> str:
        return values.get(name, default).strip()

    missing = [
        name
        for name in ("AZDO_ORG_URL", "AZDO_PROJECT", "AZDO_PAT", "AZDO_DEPLOY_PIPELINE_ID", "AZURE_LOCATION")
        if not get(name)
    ]
    if missing:
        raise ConfigError("Missing required settings: " + ", ".join(missing))

    auth_style = get("LLM_AUTH_STYLE", "bearer").lower()
    if auth_style not in ("bearer", "api-key"):
        raise ConfigError("LLM_AUTH_STYLE must be 'bearer' or 'api-key'")

    destroy_id = get("AZDO_DESTROY_PIPELINE_ID")

    return Config(
        org_url=get("AZDO_ORG_URL").rstrip("/"),
        project=get("AZDO_PROJECT"),
        pat=get("AZDO_PAT"),
        deploy_pipeline_id=_int(get("AZDO_DEPLOY_PIPELINE_ID"), "AZDO_DEPLOY_PIPELINE_ID", 1),
        destroy_pipeline_id=_int(destroy_id, "AZDO_DESTROY_PIPELINE_ID", 1) if destroy_id else None,
        pipeline_ref=get("AZDO_PIPELINE_REF", "refs/heads/main"),
        work_item_types=_csv(get("AGENT_WORK_ITEM_TYPES")),
        ignore_tag=get("AGENT_IGNORE_TAG", "interne"),
        since=get("AGENT_SINCE") or None,
        area_path=get("AGENT_AREA_PATH") or None,
        closed_states=_csv(get("AGENT_CLOSED_STATES", "Closed,Done,Removed")),
        agent_identity_ids=_csv(get("AGENT_IDENTITY_IDS")),
        team_name=get("TEAM_NAME", "golden").lower(),
        azure_location=get("AZURE_LOCATION").lower().replace(" ", ""),
        max_apps=_int(get("AGENT_MAX_APPS", "2"), "AGENT_MAX_APPS", 1),
        require_team=_bool(get("AGENT_REQUIRE_TEAM", "true"), "AGENT_REQUIRE_TEAM"),
        llm_base_url=get("LLM_BASE_URL").rstrip("/") or None,
        llm_api_key=get("LLM_API_KEY") or None,
        llm_model=get("LLM_MODEL", "DeepSeek-V4-Flash"),
        llm_auth_style=auth_style,
        llm_api_version=get("LLM_API_VERSION") or None,
        llm_json_mode=_bool(get("LLM_JSON_MODE", "true"), "LLM_JSON_MODE"),
        llm_timeout=_int(get("LLM_TIMEOUT_SECONDS", "30"), "LLM_TIMEOUT_SECONDS", 1),
        poll_seconds=_int(get("AGENT_POLL_SECONDS", "30"), "AGENT_POLL_SECONDS", 5),
        log_level=get("AGENT_LOG_LEVEL", "INFO").upper(),
        data_dir=Path(get("AGENT_DATA_DIR", "./agent-data")),
        dry_run=_bool(get("AGENT_DRY_RUN", "false"), "AGENT_DRY_RUN"),
    )
