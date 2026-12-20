#!/usr/bin/env python3
"""Final-test flight readiness checker for the AI agent and self-hosted runner pool.

    python3 -m tools.preflight                          check primary laptop (agent + runner)
    python3 -m tools.preflight --role runner            check secondary runner-only laptop
    python3 -m tools.preflight --min-runners 2          require dual-laptop active/active pool
    python3 -m tools.preflight --clean-slate            require 0 active apps before jury test
    python3 -m tools.preflight --json                   machine-readable report

All checks are strictly read-only. Secrets from .env or the environment are
redacted from every summary and detail string before printing.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.config import Config, ConfigError, load_config, parse_dotenv  # noqa: E402
from agent.devops import DevOpsClient, build_holders_wiql, build_wiql  # noqa: E402
from agent.engine import ACTIVE_STATES, PAUSE_FILE  # noqa: E402
from agent.extract import LlmError, LlmExtractor  # noqa: E402
from agent.httpclient import HttpClient, HttpError  # noqa: E402
from agent.ticket import Ticket  # noqa: E402
from agent.validate import validate  # noqa: E402

DEFAULT_POOL = "pool-equipe-golden"
DEFAULT_RG = "rg-equipe-golden"
VARIABLE_GROUP = "golden-azure"
REQUIRED_VG_VARS = (
    "ARM_CLIENT_ID",
    "ARM_CLIENT_SECRET",
    "ARM_TENANT_ID",
    "ARM_SUBSCRIPTION_ID",
    "TF_STATE_RG",
    "TF_STATE_SA",
    "TF_STATE_CONTAINER",
    "KEY_VAULT_NAME",
)
RUNNER_BINARIES = ("python3", "git", "curl", "tar", "sha256sum", "terraform", "ansible-playbook")
LLM_PROBE_TICKET = (
    "Titre : Déploiement test pré-vol\n"
    "Bonjour, pouvez-vous déployer l'application Inventaire Prévol sur Sweden Central "
    "pour l'équipe golden ? Merci."
)

_INHIBIT_LINE = re.compile(
    r"^(?P<who>.+?)\s+(?P<uid>\d+)\s+\S+\s+\d+\s+\S+\s+"
    r"(?P<what>[a-z-]+(?::[a-z-]+)*)\s+.*\s+(?P<mode>block|block-weak|delay)$"
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "ok" | "warn" | "fail" | "skip"
    summary: str
    detail: str = ""


@dataclass(frozen=True)
class PreflightOptions:
    role: str = "primary"  # "primary" | "runner"
    pool_name: str = DEFAULT_POOL
    resource_group: str = DEFAULT_RG
    min_runners: int = 1
    clean_slate: bool = False
    require_azure: bool = False
    skip_llm: bool = False
    strict: bool = False


def _runner_path(env: dict[str, str] | None = None) -> str:
    base = (env or os.environ).get("PATH", "")
    local_bin = str(Path.home() / ".local" / "bin")
    parts = [p for p in base.split(os.pathsep) if p]
    if local_bin not in parts:
        parts.insert(0, local_bin)
    return os.pathsep.join(parts)


def default_run_cmd(cmd: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, str]:
    env = {**os.environ, "PATH": _runner_path(), **(extra_env or {})}
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode, out.strip()


def default_which(binary: str) -> str | None:
    return shutil.which(binary, path=_runner_path())


@dataclass
class SystemProbe:
    """Host/OS readers, injectable in unit tests."""

    env: dict[str, str] = dataclasses.field(default_factory=lambda: dict(os.environ))
    dotenv_path: Path | None = None
    power_supply_dir: Path = Path("/sys/class/power_supply")
    osrelease_path: Path = Path("/proc/sys/kernel/osrelease")
    run_cmd: Callable[[list[str], dict[str, str] | None], tuple[int, str]] = default_run_cmd
    which: Callable[[str], str | None] = default_which
    user: str = dataclasses.field(default_factory=lambda: os.environ.get("USER") or getpass.getuser())

    @property
    def is_wsl(self) -> bool:
        if self.env.get("WSL_DISTRO_NAME"):
            return True
        try:
            return "microsoft" in self.osrelease_path.read_text(encoding="utf-8").lower()
        except OSError:
            return False


def redact_text(text: str, secrets: tuple[str, ...]) -> str:
    if not text:
        return text
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "***")
    return text


def redact_result(result: CheckResult, secrets: tuple[str, ...]) -> CheckResult:
    return CheckResult(
        name=result.name,
        status=result.status,
        summary=redact_text(result.summary, secrets),
        detail=redact_text(result.detail, secrets),
    )


def check_config(cfg: Config, probe: SystemProbe) -> CheckResult:
    if cfg.dry_run:
        return CheckResult(
            "config",
            "fail",
            "AGENT_DRY_RUN=true: the agent would write nothing during the final test",
            "Set AGENT_DRY_RUN=false in .env and restart golden-agent.service.",
        )
    warnings: list[str] = []
    if cfg.destroy_pipeline_id is None:
        warnings.append("AZDO_DESTROY_PIPELINE_ID is unset (closed tickets cannot free the 2-VM quota)")
    if probe.dotenv_path and probe.dotenv_path.is_file() and os.name == "posix":
        under_mnt = str(probe.dotenv_path.resolve()).startswith("/mnt/")
        if not (probe.is_wsl and under_mnt):
            mode = probe.dotenv_path.stat().st_mode & 0o777
            if mode & 0o077:
                warnings.append(f"{probe.dotenv_path.name} mode is {mode:03o} (recommend chmod 600)")
    base = f"project={cfg.project} location={cfg.azure_location} max_apps={cfg.max_apps} poll={cfg.poll_seconds}s"
    if warnings:
        return CheckResult("config", "warn", "; ".join(warnings), base)
    return CheckResult("config", "ok", base)


def check_pause_switch(cfg: Config) -> CheckResult:
    pause_path = cfg.data_dir / PAUSE_FILE
    if pause_path.exists():
        return CheckResult(
            "pause-switch",
            "fail",
            f"{pause_path} exists: the AI agent is globally paused",
            f"Run `rm {pause_path}` before the final test so the agent processes jury tickets.",
        )
    return CheckResult("pause-switch", "ok", f"no {PAUSE_FILE} stop file in {cfg.data_dir}")


def _read_sysfs(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def check_power(probe: SystemProbe) -> CheckResult:
    if not probe.power_supply_dir.is_dir():
        note = " (ensure Windows host is plugged into AC)" if probe.is_wsl else ""
        return CheckResult("power", "ok", f"no local battery sysfs (desktop/VM/WSL){note}")

    ac_online: bool | None = None
    batteries: list[tuple[str, int | None, str]] = []
    for entry in sorted(probe.power_supply_dir.iterdir(), key=lambda p: p.name):
        kind = _read_sysfs(entry / "type").lower()
        name = entry.name.upper()
        if kind in ("mains", "usb", "usb_pd", "usb_c") or name.startswith(("AC", "ADP")):
            online = _read_sysfs(entry / "online")
            if online in ("0", "1"):
                ac_online = bool(ac_online) or (online == "1")
        elif kind == "battery" or name.startswith("BAT"):
            raw_cap = _read_sysfs(entry / "capacity")
            cap = int(raw_cap) if raw_cap.isdigit() else None
            bat_status = _read_sysfs(entry / "status")
            batteries.append((entry.name, cap, bat_status))

    if not batteries:
        note = " (ensure Windows host is plugged into AC)" if probe.is_wsl else ""
        return CheckResult("power", "ok", f"no battery detected (desktop/VM/WSL){note}")

    caps = [cap for _, cap, _ in batteries if cap is not None]
    min_cap = min(caps) if caps else None
    statuses = {st.lower() for _, _, st in batteries if st}
    charging_or_full = bool(statuses) and statuses <= {"charging", "full", "not charging"}

    if ac_online is True or (ac_online is None and charging_or_full):
        cap_part = f" (battery {min_cap}%)" if min_cap is not None else ""
        return CheckResult("power", "ok", f"AC power connected{cap_part}")

    cap_label = f"{min_cap}%" if min_cap is not None else "unknown %"
    if min_cap is not None and min_cap < 30:
        return CheckResult(
            "power",
            "fail",
            f"running on battery at {cap_label}",
            "Plug in the laptop charger before the unattended final test.",
        )
    return CheckResult(
        "power",
        "warn",
        f"running on battery ({cap_label})",
        "Plug in the laptop charger so the machine cannot drain during a 45-min window.",
    )


def parse_sleep_blockers(inhibit_output: str) -> list[tuple[str, int, str]]:
    """Return (who, uid, what) tuples holding a hard `block` lock on `sleep` or `handle-lid-switch`."""
    holders: list[tuple[str, int, str]] = []
    for raw in inhibit_output.splitlines():
        line = raw.strip()
        m = _INHIBIT_LINE.match(line)
        if not m or m.group("mode") != "block":
            continue
        what = m.group("what")
        if set(what.split(":")) & {"sleep", "handle-lid-switch"}:
            holders.append((m.group("who").strip(), int(m.group("uid")), what))
    return holders


def check_sleep_guard(probe: SystemProbe, role: str = "primary") -> CheckResult:
    if probe.is_wsl:
        return CheckResult(
            "sleep-guard",
            "warn",
            "WSL detected: Linux cannot block Windows host sleep",
            "Set Windows Power & Sleep -> 'Never' on AC power and disable lid-close sleep.",
        )
    if not probe.which("systemd-inhibit"):
        return CheckResult("sleep-guard", "warn", "systemd-inhibit not found; verify OS auto-suspend is disabled")

    rc, out = probe.run_cmd(["systemd-inhibit", "--list", "--no-legend", "--no-pager"], {"COLUMNS": "240"})
    if rc != 0:
        return CheckResult("sleep-guard", "warn", f"could not read systemd inhibitors ({out or f'exit {rc}'})")

    holders = parse_sleep_blockers(out)
    linger_off = False
    if role == "primary" and probe.which("loginctl") and probe.user:
        l_rc, l_out = probe.run_cmd(["loginctl", "show-user", probe.user, "--property=Linger"], None)
        linger_off = l_rc == 0 and "Linger=no" in l_out
    linger_note = " (loginctl linger is off: run `loginctl enable-linger`)" if linger_off else ""

    sleep_holders = [(who, uid, what) for who, uid, what in holders if "sleep" in what.split(":")]
    lid_holders = [(who, uid, what) for who, uid, what in holders if "handle-lid-switch" in what.split(":")]
    if not sleep_holders:
        return CheckResult(
            "sleep-guard",
            "warn",
            f"no active systemd sleep block lock{linger_note}",
            "Run `tools/install-runner.sh --stay-awake` (or `tools/install-agent-service.sh` on the primary laptop).",
        )

    who_list = ", ".join(f"{who} (uid={uid}) [{what}]" for who, uid, what in holders)
    if not lid_holders:
        return CheckResult(
            "sleep-guard",
            "warn",
            f"sleep is blocked ({who_list}), but handle-lid-switch is not",
            "Closing the lid will still suspend (`LidSwitchIgnoreInhibited=yes`); "
            "run `tools/install-runner.sh --stay-awake`.",
        )

    root_sleep = any(uid == 0 for _, uid, _ in sleep_holders)
    root_lid = any(uid == 0 for _, uid, _ in lid_holders)
    if not (root_sleep and root_lid):
        return CheckResult(
            "sleep-guard",
            "warn",
            f"user-session sleep+lid lock active ({who_list}), but not owned by root",
            "Polkit refuses user locks after a reboot before desktop login; "
            "run `tools/install-runner.sh --stay-awake` for a boot-safe root lock.",
        )

    if linger_off:
        return CheckResult(
            "sleep-guard",
            "warn",
            f"root sleep+lid lock active ({who_list}){linger_note}",
            "Enable linger on the primary laptop so golden-agent.service starts at boot without login.",
        )
    return CheckResult("sleep-guard", "ok", f"boot-safe root sleep+lid lock active: {who_list}")


def check_local_role(probe: SystemProbe, role: str) -> CheckResult:
    missing = [cmd for cmd in RUNNER_BINARIES if not probe.which(cmd)]
    if missing:
        return CheckResult(
            "local-role",
            "fail",
            f"missing pipeline binaries on PATH: {', '.join(missing)}",
            "Run `tools/install-runner.sh --check` to verify local runner prerequisites.",
        )

    if not probe.which("ansible-galaxy"):
        return CheckResult("local-role", "fail", "ansible-galaxy missing from PATH")
    _, gal_out = probe.run_cmd(["ansible-galaxy", "collection", "list"], None)
    if "community.postgresql" not in gal_out:
        return CheckResult(
            "local-role",
            "fail",
            "Ansible collection community.postgresql is not installed",
            "Run `ansible-galaxy collection install -r ansible/requirements.yml`.",
        )

    if not probe.which("systemctl"):
        return CheckResult("local-role", "ok", f"role={role}: all local pipeline binaries & collections ready")

    rc, state = probe.run_cmd(["systemctl", "--user", "is-active", "golden-agent.service"], None)
    agent_active = rc == 0 and state.splitlines()[0].strip() == "active"

    if role == "primary":
        if not agent_active:
            return CheckResult(
                "local-role",
                "warn",
                "golden-agent.service is not active on this primary machine",
                "Start it with `systemctl --user start golden-agent.service` (or run `python3 -m agent`).",
            )
        return CheckResult("local-role", "ok", "role=primary: golden-agent.service active + runner toolchain ready")

    # role == "runner" (secondary runner-only laptop)
    if agent_active:
        return CheckResult(
            "local-role",
            "fail",
            "golden-agent.service is active on a `--role runner` secondary machine",
            "Stop it (`systemctl --user stop golden-agent.service`) so two AI agents do not post duplicate comments.",
        )
    return CheckResult(
        "local-role",
        "ok",
        "role=runner: golden-agent stopped (no split-brain) + runner toolchain ready",
    )


def check_devops_pipelines(cfg: Config, devops: DevOpsClient) -> CheckResult:
    try:
        who = devops.whoami()
        ident = devops.identity_id()
    except (HttpError, OSError) as exc:
        return CheckResult("devops-pipelines", "fail", f"Azure DevOps authentication failed: {exc}")

    checked: list[str] = []
    for label, pid in (("deploy", cfg.deploy_pipeline_id), ("destroy", cfg.destroy_pipeline_id)):
        if pid is None:
            continue
        try:
            info = devops.get_pipeline(pid)
            checked.append(f"{label}=#{pid} ({info.get('name') or 'ok'})")
        except (HttpError, OSError) as exc:
            return CheckResult("devops-pipelines", "fail", f"{label} pipeline #{pid} unreachable: {exc}")

    vg_note = ""
    try:
        groups = devops.get_variable_groups(VARIABLE_GROUP)
        if not groups:
            return CheckResult(
                "devops-pipelines",
                "fail",
                f"variable group '{VARIABLE_GROUP}' not found in project {cfg.project}",
            )
        defined = set((groups[0].get("variables") or {}).keys())
        missing_vars = [k for k in REQUIRED_VG_VARS if k not in defined]
        if missing_vars:
            return CheckResult(
                "devops-pipelines",
                "fail",
                f"variable group '{VARIABLE_GROUP}' is missing: {', '.join(missing_vars)}",
            )
        vg_note = f", variable group '{VARIABLE_GROUP}' ok"
    except HttpError as exc:
        if exc.status in (401, 403):
            vg_note = f" ('{VARIABLE_GROUP}' not readable by this PAT: HTTP {exc.status})"
        else:
            return CheckResult("devops-pipelines", "fail", f"variable group check failed: {exc}")
    except OSError as exc:
        return CheckResult("devops-pipelines", "fail", f"variable group check failed: {exc}")

    return CheckResult(
        "devops-pipelines",
        "ok",
        f"authenticated as {who} ({ident[:8]}…); {', '.join(checked)}{vg_note}",
    )


def check_runner_pool(devops: DevOpsClient, opts: PreflightOptions) -> CheckResult:
    try:
        agents = devops.list_pool_agents(opts.pool_name)
    except HttpError as exc:
        if exc.status == 404:
            return CheckResult("runner-pool", "fail", f"pool '{opts.pool_name}' not found in Azure DevOps")
        if exc.status in (401, 403):
            return CheckResult(
                "runner-pool",
                "warn",
                f"PAT lacks Agent Pools (Read) scope to inspect '{opts.pool_name}' (HTTP {exc.status})",
            )
        return CheckResult("runner-pool", "fail", f"could not query pool '{opts.pool_name}': {exc}")
    except OSError as exc:
        return CheckResult("runner-pool", "fail", f"could not query pool '{opts.pool_name}': {exc}")

    online = [a for a in agents if a.online]
    offline = [a for a in agents if not a.online]
    online_desc = ", ".join(f"{a.name} ({'busy' if a.busy else 'idle'})" for a in online)
    offline_desc = f"; offline/disabled: {', '.join(a.name for a in offline)}" if offline else ""

    if len(online) < opts.min_runners:
        return CheckResult(
            "runner-pool",
            "fail",
            f"{len(online)}/{opts.min_runners} required online runner(s) in '{opts.pool_name}'{offline_desc}",
            "Start the self-hosted runner service or register the 2nd laptop with `tools/install-runner.sh`.",
        )

    if len(online) == 1:
        return CheckResult(
            "runner-pool",
            "ok",
            f"1 online runner in '{opts.pool_name}': {online_desc}{offline_desc}",
            "Tip: register a 2nd laptop runner in pool-equipe-golden for parallel 2-VM deploys & Wi-Fi failover.",
        )
    return CheckResult(
        "runner-pool",
        "ok",
        f"{len(online)} online runners in '{opts.pool_name}' (dual-laptop parallel pool ready): "
        f"{online_desc}{offline_desc}",
    )


def collect_active_tickets(cfg: Config, devops: DevOpsClient) -> list[Ticket]:
    wiql = build_wiql(cfg.work_item_types, cfg.ignore_tag, cfg.since, cfg.area_path)
    holders_wiql = build_holders_wiql(ACTIVE_STATES)
    ids = set(devops.query_ids(wiql)) | set(devops.query_ids(holders_wiql))
    if not ids:
        return []
    tickets = [Ticket.from_api(w) for w in devops.get_work_items(sorted(ids))]
    return [t for t in tickets if t.agent_state in ACTIVE_STATES]


def check_boards_quota(cfg: Config, devops: DevOpsClient, opts: PreflightOptions) -> tuple[CheckResult, list[Ticket]]:
    try:
        active = collect_active_tickets(cfg, devops)
    except (HttpError, OSError) as exc:
        return CheckResult("boards-quota", "fail", f"could not query Azure Boards tickets: {exc}"), []

    stuck = [t for t in active if t.agent_state == "cleanup-failed"]
    if stuck:
        ids = ", ".join(f"#{t.id} ({t.app_slug or '?'})" for t in stuck)
        return (
            CheckResult(
                "boards-quota",
                "fail",
                f"cleanup-failed ticket(s) holding quota: {ids}",
                "Destroy leftover Azure resources and clear the stuck ticket before the final test.",
            ),
            active,
        )

    count = len(active)
    if count == 0:
        return (
            CheckResult(
                "boards-quota",
                "ok",
                f"0/{cfg.max_apps} quota slots in use — full {cfg.max_apps * 2} vCPU capacity free",
            ),
            active,
        )

    holders = ", ".join(f"#{t.id} ({t.app_slug or '?'}:{t.agent_state})" for t in active)
    if opts.clean_slate:
        return (
            CheckResult(
                "boards-quota",
                "fail",
                f"--clean-slate requires 0 active apps, found {count}/{cfg.max_apps}: {holders}",
                "Close test tickets and wait for agent:decommissioned before the jury starts.",
            ),
            active,
        )
    if count >= cfg.max_apps:
        return (
            CheckResult(
                "boards-quota",
                "warn",
                f"capacity full ({count}/{cfg.max_apps} active slots: {holders}) — new tickets will queue",
                "Close finished test tickets to free vCPU slots before the final test.",
            ),
            active,
        )
    return (
        CheckResult("boards-quota", "warn", f"{count}/{cfg.max_apps} slot(s) currently active: {holders}"),
        active,
    )


def check_azure_arm(
    cfg: Config,
    probe: SystemProbe,
    opts: PreflightOptions,
    active_tickets: list[Ticket],
    http: HttpClient | None = None,
) -> tuple[CheckResult, tuple[str, ...]]:
    """Verify rg-equipe-golden, Storage Account, Key Vault, live VM count and orphan VMs via ARM."""
    creds = {
        k: probe.env.get(k, "").strip()
        for k in ("ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_TENANT_ID", "ARM_SUBSCRIPTION_ID")
    }
    extra_secrets = tuple(v for k, v in creds.items() if k == "ARM_CLIENT_SECRET" and v)
    if not all(creds.values()):
        if opts.require_azure:
            missing = [k for k, v in creds.items() if not v]
            return (
                CheckResult("azure-arm", "fail", f"--require-azure set but missing: {', '.join(missing)}"),
                extra_secrets,
            )
        return (
            CheckResult(
                "azure-arm",
                "skip",
                "ARM_* not exported locally (verified via pipeline variable group); "
                "export ARM_* for live RG/orphan-VM check",
            ),
            extra_secrets,
        )

    client = http or HttpClient(retries=1)
    token_body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": creds["ARM_CLIENT_ID"],
            "client_secret": creds["ARM_CLIENT_SECRET"],
            "scope": "https://management.azure.com/.default",
        }
    ).encode("utf-8")
    token_url = f"https://login.microsoftonline.com/{urllib.parse.quote(creds['ARM_TENANT_ID'])}/oauth2/v2.0/token"
    try:
        tok_data = client.request(
            "POST",
            token_url,
            raw_body=token_body,
            content_type="application/x-www-form-urlencoded",
            timeout=15,
        ).json()
        access_token = str((tok_data or {}).get("access_token") or "")
        if not access_token:
            return CheckResult("azure-arm", "fail", "Entra ID token response contained no access_token"), extra_secrets
    except (HttpError, OSError) as exc:
        return CheckResult("azure-arm", "fail", f"Azure service principal authentication failed: {exc}"), extra_secrets

    extra_secrets = (*extra_secrets, access_token)
    auth = {"Authorization": f"Bearer {access_token}"}
    sub = urllib.parse.quote(creds["ARM_SUBSCRIPTION_ID"])
    rg = urllib.parse.quote(opts.resource_group)
    rg_base = f"https://management.azure.com/subscriptions/{sub}/resourcegroups/{rg}"

    try:
        rg_info = client.request("GET", f"{rg_base}?api-version=2021-04-01", headers=auth, timeout=15).json() or {}
        resources = (
            client.request("GET", f"{rg_base}/resources?api-version=2021-04-01", headers=auth, timeout=15).json() or {}
        ).get("value") or []
    except (HttpError, OSError) as exc:
        return (
            CheckResult("azure-arm", "fail", f"cannot read resource group '{opts.resource_group}': {exc}"),
            extra_secrets,
        )

    rg_loc = str(rg_info.get("location") or "").lower().replace(" ", "")
    if rg_loc and rg_loc != cfg.azure_location:
        return (
            CheckResult(
                "azure-arm",
                "fail",
                f"AZURE_LOCATION={cfg.azure_location} does not match {opts.resource_group} location ({rg_loc})",
            ),
            extra_secrets,
        )

    storage = [r for r in resources if str(r.get("type") or "").lower() == "microsoft.storage/storageaccounts"]
    vaults = [r for r in resources if str(r.get("type") or "").lower() == "microsoft.keyvault/vaults"]
    vms = [r for r in resources if str(r.get("type") or "").lower() == "microsoft.compute/virtualmachines"]

    if not storage or not vaults:
        missing_shared = []
        if not storage:
            missing_shared.append("Storage Account (Terraform state)")
        if not vaults:
            missing_shared.append("Key Vault")
        return (
            CheckResult(
                "azure-arm",
                "fail",
                f"missing bootstrap resource(s) in {opts.resource_group}: {', '.join(missing_shared)}",
            ),
            extra_secrets,
        )

    known_slugs = {t.app_slug for t in active_tickets if t.app_slug}
    orphans: list[str] = []
    for vm in vms:
        vm_name = str(vm.get("name") or "")
        tags = vm.get("tags") or {}
        slug = str(tags.get("app") or (vm_name[3:] if vm_name.startswith("vm-") else ""))
        if not slug or slug not in known_slugs:
            orphans.append(vm_name)

    if orphans:
        return (
            CheckResult(
                "azure-arm",
                "fail",
                f"orphan VM(s) in {opts.resource_group} with no active Boards ticket: {', '.join(sorted(orphans))}",
                "Destroy orphan VMs before the final test so they do not exhaust the 4 vCPU quota.",
            ),
            extra_secrets,
        )

    if len(vms) > cfg.max_apps:
        return (
            CheckResult(
                "azure-arm",
                "fail",
                f"{len(vms)} live VMs in {opts.resource_group} exceed AGENT_MAX_APPS={cfg.max_apps} (4 vCPU limit)",
            ),
            extra_secrets,
        )

    if opts.clean_slate and vms:
        names = ", ".join(sorted(str(v.get("name") or "?") for v in vms))
        return (
            CheckResult("azure-arm", "fail", f"--clean-slate set, but {len(vms)} VM(s) still exist in Azure: {names}"),
            extra_secrets,
        )

    return (
        CheckResult(
            "azure-arm",
            "ok",
            f"{opts.resource_group} ({rg_loc or cfg.azure_location}): "
            f"{len(storage)} storage, {len(vaults)} vault, {len(vms)}/{cfg.max_apps} live VM(s), 0 orphans",
        ),
        extra_secrets,
    )


def check_llm(cfg: Config, opts: PreflightOptions, llm: LlmExtractor | None = None) -> CheckResult:
    if opts.skip_llm:
        return CheckResult("llm-probe", "skip", "skipped (--skip-llm)")
    if not cfg.llm_enabled:
        return CheckResult(
            "llm-probe",
            "fail",
            "LLM_BASE_URL or LLM_API_KEY is empty (free-text tickets would fall back to strict label rules)",
        )
    extractor = llm or LlmExtractor(
        cfg.llm_base_url or "",
        cfg.llm_api_key or "",
        cfg.llm_model,
        auth_style=cfg.llm_auth_style,
        api_version=cfg.llm_api_version,
        json_mode=cfg.llm_json_mode,
        timeout=cfg.llm_timeout,
    )
    started = time.monotonic()
    try:
        extraction = extractor.extract(LLM_PROBE_TICKET)
    except LlmError as exc:
        return CheckResult("llm-probe", "fail", f"LLM extraction probe failed: {exc}")
    elapsed = time.monotonic() - started

    verdict = validate(extraction, location=cfg.azure_location, team_name=cfg.team_name, require_team=cfg.require_team)
    if not verdict.ok or verdict.request is None or verdict.request.app_slug != "inventaire-prevol":
        return CheckResult(
            "llm-probe",
            "fail",
            f"unexpected probe extraction: app={extraction.app_name!r} "
            f"region={extraction.region!r} team={extraction.team!r}",
        )
    if elapsed > 12.0:
        return CheckResult(
            "llm-probe",
            "warn",
            f"model={cfg.llm_model} answered correctly in {elapsed:.1f}s (slow > 12s)",
        )
    return CheckResult("llm-probe", "ok", f"model={cfg.llm_model} extracted prose ticket in {elapsed:.1f}s")


def run_preflight(
    cfg: Config,
    opts: PreflightOptions,
    *,
    probe: SystemProbe | None = None,
    devops: DevOpsClient | None = None,
    arm_http: HttpClient | None = None,
    llm: LlmExtractor | None = None,
) -> list[CheckResult]:
    sys_probe = probe or SystemProbe()
    azdo = devops or DevOpsClient(cfg.org_url, cfg.project, cfg.pat, dry_run=True)

    raw_results: list[CheckResult] = [
        check_config(cfg, sys_probe),
        check_pause_switch(cfg),
        check_power(sys_probe),
        check_sleep_guard(sys_probe, opts.role),
        check_local_role(sys_probe, opts.role),
        check_devops_pipelines(cfg, azdo),
        check_runner_pool(azdo, opts),
    ]
    quota_result, active_tickets = check_boards_quota(cfg, azdo, opts)
    raw_results.append(quota_result)

    arm_result, arm_secrets = check_azure_arm(cfg, sys_probe, opts, active_tickets, http=arm_http)
    raw_results.append(arm_result)
    raw_results.append(check_llm(cfg, opts, llm=llm))

    all_secrets = (*cfg.secrets, *arm_secrets)
    return [redact_result(r, all_secrets) for r in raw_results]


def format_report(results: list[CheckResult], opts: PreflightOptions) -> str:
    badges = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]", "skip": "[SKIP]"}
    lines = [f"Golden Preflight — role={opts.role} pool={opts.pool_name} min_runners={opts.min_runners}"]
    lines.append("-" * len(lines[0]))
    for r in results:
        lines.append(f"{badges.get(r.status, '[????]')} {r.name:17} {r.summary}")
        if r.detail:
            lines.append(f"                         -> {r.detail}")
    counts = {s: sum(1 for r in results if r.status == s) for s in ("ok", "warn", "fail", "skip")}
    ready = counts["fail"] == 0 and (not opts.strict or counts["warn"] == 0)
    verdict = "READY FOR FINAL TEST" if ready else "NOT READY — fix failed checks above"
    lines.append("-" * len(lines[0]))
    lines.append(f"{verdict} ({counts['ok']} ok, {counts['warn']} warn, {counts['fail']} fail, {counts['skip']} skip)")
    return "\n".join(lines)


def _merged_env(dotenv_path: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if dotenv_path is not None and dotenv_path.is_file():
        values.update(parse_dotenv(dotenv_path.read_text(encoding="utf-8")))
    values.update(os.environ)
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", default=str(ROOT / ".env"), help="path to .env file (default: <repo>/.env)")
    parser.add_argument(
        "--role",
        choices=("primary", "runner"),
        default="primary",
        help="primary = runs AI agent + runner; runner = secondary runner-only laptop (must not run AI agent)",
    )
    parser.add_argument("--pool", help=f"Azure Pipelines agent pool name (default: $AZDO_AGENT_POOL or {DEFAULT_POOL})")
    parser.add_argument(
        "--resource-group",
        help=f"Azure resource group name (default: $AZURE_RESOURCE_GROUP or {DEFAULT_RG})",
    )
    parser.add_argument(
        "--min-runners",
        type=int,
        default=1,
        help="minimum online self-hosted runners required (use 2 for dual-laptop parallel pool)",
    )
    parser.add_argument("--clean-slate", action="store_true", help="fail if any app/VM slot is currently occupied")
    parser.add_argument("--require-azure", action="store_true", help="fail if ARM_* credentials are not exported")
    parser.add_argument("--skip-llm", action="store_true", help="skip the live 1-request LLM probe")
    parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")
    args = parser.parse_args(argv)

    dotenv = Path(args.env_file) if args.env_file else None
    env_map = _merged_env(dotenv)
    try:
        cfg = load_config(env=env_map, dotenv_path=None)
    except ConfigError as exc:
        if args.json:
            print(json.dumps({"ready": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"[FAIL] config            {exc}", file=sys.stderr)
        return 2

    opts = PreflightOptions(
        role=args.role,
        pool_name=(args.pool or env_map.get("AZDO_AGENT_POOL") or DEFAULT_POOL).strip(),
        resource_group=(args.resource_group or env_map.get("AZURE_RESOURCE_GROUP") or DEFAULT_RG).strip(),
        min_runners=max(1, args.min_runners),
        clean_slate=args.clean_slate,
        require_azure=args.require_azure,
        skip_llm=args.skip_llm,
        strict=args.strict,
    )
    probe = SystemProbe(env=env_map, dotenv_path=dotenv)
    results = run_preflight(cfg, opts, probe=probe)
    failed = any(r.status == "fail" for r in results) or (opts.strict and any(r.status == "warn" for r in results))

    if args.json:
        payload = {
            "ready": not failed,
            "role": opts.role,
            "pool": opts.pool_name,
            "minRunners": opts.min_runners,
            "checks": [dataclasses.asdict(r) for r in results],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_report(results, opts))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
