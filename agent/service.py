"""Polling loop: one cycle every AGENT_POLL_SECONDS, never dies on an error."""

from __future__ import annotations

import logging
import signal
import threading
import time

from .config import Config
from .devops import DevOpsClient
from .engine import Engine
from .extract import Extractor, LlmExtractor

log = logging.getLogger(__name__)


def build_engine(cfg: Config) -> Engine:
    devops = DevOpsClient(cfg.org_url, cfg.project, cfg.pat, dry_run=cfg.dry_run)
    llm = None
    if cfg.llm_enabled:
        llm = LlmExtractor(
            cfg.llm_base_url or "",
            cfg.llm_api_key or "",
            cfg.llm_model,
            auth_style=cfg.llm_auth_style,
            api_version=cfg.llm_api_version,
            json_mode=cfg.llm_json_mode,
            timeout=cfg.llm_timeout,
        )
    else:
        log.warning("LLM not configured: rule-based extraction only")
    return Engine(cfg, devops, Extractor(llm))


def run_forever(cfg: Config, once: bool = False) -> int:
    engine = build_engine(cfg)
    stop = threading.Event()

    def _stop(signum, _frame):
        log.info("signal %s received, stopping after the current cycle", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    log.info(
        "agent started",
        extra={
            "data": {
                "project": cfg.project,
                "location": cfg.azure_location,
                "poll": cfg.poll_seconds,
                "dry_run": cfg.dry_run,
                "llm": cfg.llm_enabled,
                "max_apps": cfg.max_apps,
            }
        },
    )
    cycle = 0
    failures = 0
    while not stop.is_set():
        cycle += 1
        started = time.monotonic()
        try:
            summary = engine.run_cycle()
            failures = 0
            log.info(
                "heartbeat",
                extra={"data": {"cycle": cycle, "seconds": round(time.monotonic() - started, 1), **summary}},
            )
        except Exception:
            failures += 1
            log.exception("cycle %d failed (%d in a row)", cycle, failures)
        if once:
            break
        # Back off a little when Azure DevOps keeps failing, up to 5 minutes.
        delay = min(cfg.poll_seconds * (2 ** min(failures, 4)), 300) if failures else cfg.poll_seconds
        stop.wait(max(0.0, delay - (time.monotonic() - started)))
    log.info("agent stopped")
    return 0
