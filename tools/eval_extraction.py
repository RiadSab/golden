#!/usr/bin/env python3
"""Run the real LLM on the ticket test set and score it (task T0.8 / T1.10).

    python3 tools/eval_extraction.py [--env-file .env]

Reads LLM_* settings from .env. Sends only the synthetic tickets of
agent/tests/data/tickets.json. Prints one line per ticket and the score.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.config import load_config  # noqa: E402
from agent.extract import LlmError, LlmExtractor  # noqa: E402
from agent.validate import normalize_region, normalize_team, slugify, validate  # noqa: E402


def same(field: str, got, expected) -> bool:
    if expected is None or got is None:
        return got is expected
    if field == "app_name":
        return slugify(got) == slugify(expected)
    if field == "region":
        return (normalize_region(got) or got.lower()) == (normalize_region(expected) or expected.lower())
    return normalize_team(got) == normalize_team(expected)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    args = parser.parse_args()

    cfg = load_config(dotenv_path=args.env_file)
    if not cfg.llm_enabled:
        print("LLM_BASE_URL and LLM_API_KEY must be set in .env", file=sys.stderr)
        return 2
    llm = LlmExtractor(
        cfg.llm_base_url,
        cfg.llm_api_key,
        cfg.llm_model,
        auth_style=cfg.llm_auth_style,
        api_version=cfg.llm_api_version,
        json_mode=cfg.llm_json_mode,
        timeout=cfg.llm_timeout,
    )

    cases = json.loads((ROOT / "agent/tests/data/tickets.json").read_text(encoding="utf-8"))
    passed, latencies = 0, []
    for case in cases:
        started = time.monotonic()
        try:
            got = llm.extract(case["text"])
            error = ""
        except LlmError as exc:
            got, error = None, str(exc)
        latencies.append(time.monotonic() - started)
        if got is None:
            print(f"ERROR {case['id']:32} {error}")
            continue
        fields_ok = all(same(f, getattr(got, f), v) for f, v in case["expected"].items())
        decision = "deploy" if validate(got, location=cfg.azure_location, team_name=cfg.team_name).ok else "ask"
        ok = fields_ok and decision == case["decision"]
        passed += ok
        print(
            f"{'PASS ' if ok else 'FAIL '} {case['id']:32} {latencies[-1]:5.1f}s "
            f"app={got.app_name!r} region={got.region!r} team={got.team!r} -> {decision}"
        )

    print(
        f"\n{passed}/{len(cases)} passed · mean latency {sum(latencies) / len(latencies):.1f}s "
        f"· max {max(latencies):.1f}s · model {cfg.llm_model}"
    )
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
