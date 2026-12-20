"""Command line.

python -m agent              run forever (the service)
python -m agent --once       one polling cycle, then exit
python -m agent --dry-run    read tickets and log decisions, write nothing
python -m agent --check      check the configuration, Azure DevOps and the LLM
python -m agent --extract F  show what the agent understands of a ticket text file
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .logs import setup_logging


def _extract(path: str, cfg) -> int:
    from .service import build_engine
    from .validate import validate

    engine = build_engine(cfg)
    text = Path(path).read_text(encoding="utf-8")
    extraction = engine.extractor.extract(text)
    result = validate(extraction, location=cfg.azure_location, team_name=cfg.team_name, require_team=cfg.require_team)
    print(
        json.dumps(
            {
                "extraction": dataclasses.asdict(extraction),
                "ok": result.ok,
                "request": dataclasses.asdict(result.request) if result.request else None,
                "problems": [dataclasses.asdict(p) for p in result.problems],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _check(cfg) -> int:
    from .devops import DevOpsClient

    print(
        f"config ok: project={cfg.project} location={cfg.azure_location} "
        f"deploy_pipeline={cfg.deploy_pipeline_id} destroy_pipeline={cfg.destroy_pipeline_id}"
    )
    status = 0
    try:
        devops = DevOpsClient(cfg.org_url, cfg.project, cfg.pat)
        print(f"azure devops ok: authenticated as {devops.whoami()} (identity id {devops.identity_id()})")
    except Exception as exc:  # noqa: BLE001 - report any failure
        print(f"azure devops FAILED: {exc}")
        status = 1
    if cfg.llm_enabled:
        from .extract import LlmExtractor

        try:
            ex = LlmExtractor(
                cfg.llm_base_url,
                cfg.llm_api_key,
                cfg.llm_model,
                auth_style=cfg.llm_auth_style,
                api_version=cfg.llm_api_version,
                json_mode=cfg.llm_json_mode,
                timeout=cfg.llm_timeout,
            ).extract("Titre : Déployer l'application demo\nRégion : Sweden Central\nÉquipe : golden")
            print(f"llm ok: {dataclasses.asdict(ex)}")
        except Exception as exc:  # noqa: BLE001
            print(f"llm FAILED: {exc}")
            status = 1
    else:
        print("llm not configured (LLM_BASE_URL / LLM_API_KEY empty): rule-based fallback only")
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent", description="AI deployment agent of team golden")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="never write to Azure DevOps")
    parser.add_argument("--check", action="store_true", help="check configuration and connectivity")
    parser.add_argument("--extract", metavar="FILE", help="extract and validate a ticket text file")
    parser.add_argument("--env-file", default=".env", help="path of the .env file (default: .env)")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(dotenv_path=args.env_file)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        cfg = dataclasses.replace(cfg, dry_run=True)

    setup_logging(cfg.log_level, cfg.data_dir, cfg.secrets)

    if args.check:
        return _check(cfg)
    if args.extract:
        return _extract(args.extract, cfg)

    from .service import run_forever

    return run_forever(cfg, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
