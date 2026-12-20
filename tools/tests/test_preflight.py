import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent.devops import PoolAgent
from agent.extract import LlmFilteredError
from agent.httpclient import HttpClient, HttpError, Response
from agent.tests.fakes import FakeDevOps, FakeLlm, make_config
from agent.validate import Extraction
from tools import preflight
from tools.preflight import (
    REQUIRED_VG_VARS,
    PreflightOptions,
    SystemProbe,
    check_azure_arm,
    check_boards_quota,
    check_config,
    check_local_role,
    check_pause_switch,
    check_power,
    check_runner_pool,
    check_sleep_guard,
    main,
    parse_sleep_blockers,
    run_preflight,
)

ROOT = Path(__file__).resolve().parents[2]

REAL_INHIBIT_SAMPLE = "\n".join(
    [
        "ModemManager      0    root     3408   ModemManager    sleep                               "
        "ModemManager needs to reset devices          delay",
        "akhbabez          1000 akhbabez 7170   gsd-media-keys  handle-power-key:handle-suspend-key "
        "GNOME handling keypresses                    block",
        "akhbabez          1000 akhbabez 6989   gnome-session-s sleep                               "
        "user session inhibited                       block-weak",
        "golden-stay-awake 0    root     922783 systemd-inhibit sleep:idle:handle-lid-switch        "
        "Unattended hackathon final test              block",
    ]
)


class PreflightFakeDevOps(FakeDevOps):
    def __init__(self) -> None:
        super().__init__()
        self.user_name = "Golden Service"
        self.pipelines = {1: {"id": 1, "name": "deploy"}, 2: {"id": 2, "name": "destroy"}}
        self.variable_groups = [{"name": "golden-azure", "variables": {k: {} for k in REQUIRED_VG_VARS}}]
        self.pool_agents = [
            PoolAgent(id=1, name="golden-7440", status="online", enabled=True, busy=False),
            PoolAgent(id=2, name="golden-laptop2", status="online", enabled=True, busy=False),
        ]

    def whoami(self) -> str:
        return self.user_name

    def get_pipeline(self, pipeline_id: int) -> dict:
        if pipeline_id not in self.pipelines:
            raise HttpError(404, "pipeline not found")
        return self.pipelines[pipeline_id]

    def get_variable_groups(self, group_name: str) -> list[dict]:
        return [g for g in self.variable_groups if g["name"].lower() == group_name.lower()]

    def list_pool_agents(self, pool_name: str) -> list[PoolAgent]:
        return list(self.pool_agents)


def make_probe(
    tmp: Path,
    *,
    inhibit_out: str = REAL_INHIBIT_SAMPLE,
    agent_state: str = "active",
    collections: str = "community.postgresql 3.8.0",
    linger: str = "Linger=yes",
    missing_bins: set[str] | None = None,
    env: dict[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> SystemProbe:
    missing = missing_bins or set()

    def fake_which(binary: str) -> str | None:
        return None if binary in missing else f"/usr/bin/{binary}"

    def fake_run(cmd: list[str], _extra: dict[str, str] | None = None) -> tuple[int, str]:
        if cmd[0] == "systemd-inhibit":
            return 0, inhibit_out
        if cmd[:2] == ["loginctl", "show-user"]:
            return 0, linger
        if cmd[:2] == ["ansible-galaxy", "collection"]:
            return 0, collections
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return (0 if agent_state == "active" else 3), agent_state
        return 0, ""

    osrelease = tmp / "osrelease"
    osrelease.write_text("6.14.0-generic", encoding="utf-8")
    return SystemProbe(
        env=env or {},
        dotenv_path=dotenv_path,
        power_supply_dir=tmp / "no-power-supply",
        osrelease_path=osrelease,
        run_cmd=fake_run,
        which=fake_which,
        user="tester",
    )


class IndividualCheckTests(unittest.TestCase):
    def test_config_rejects_dry_run_and_warns_on_open_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            probe = make_probe(t)
            self.assertEqual(check_config(make_config(dry_run=True), probe).status, "fail")

            env_file = t / ".env"
            env_file.write_text("X=1\n", encoding="utf-8")
            env_file.chmod(0o644)
            probe.dotenv_path = env_file
            res = check_config(make_config(destroy_pipeline_id=None), probe)
            self.assertEqual(res.status, "warn")
            self.assertIn("AZDO_DESTROY_PIPELINE_ID", res.summary)
            if os.name == "posix":
                self.assertIn("644", res.summary)

    def test_pause_switch_blocks_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = make_config(data_dir=t)
            self.assertEqual(check_pause_switch(cfg).status, "ok")
            (t / "PAUSE").write_text("", encoding="utf-8")
            self.assertEqual(check_pause_switch(cfg).status, "fail")

    def test_power_supply_ac_vs_battery_levels(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ps = t / "power_supply"
            (ps / "AC0").mkdir(parents=True)
            (ps / "BAT0").mkdir(parents=True)
            (ps / "AC0" / "type").write_text("Mains\n", encoding="utf-8")
            (ps / "BAT0" / "type").write_text("Battery\n", encoding="utf-8")
            (ps / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")

            probe = make_probe(t)
            probe.power_supply_dir = ps

            (ps / "AC0" / "online").write_text("1\n", encoding="utf-8")
            (ps / "BAT0" / "capacity").write_text("88\n", encoding="utf-8")
            self.assertEqual(check_power(probe).status, "ok")

            (ps / "AC0" / "online").write_text("0\n", encoding="utf-8")
            self.assertEqual(check_power(probe).status, "warn")

            (ps / "BAT0" / "capacity").write_text("19\n", encoding="utf-8")
            self.assertEqual(check_power(probe).status, "fail")

    def test_sleep_guard_parses_real_systemd_table_accurately(self):
        holders = parse_sleep_blockers(REAL_INHIBIT_SAMPLE)
        self.assertEqual(holders, [("golden-stay-awake", 0, "sleep:idle:handle-lid-switch")])

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            self.assertEqual(check_sleep_guard(make_probe(t), "primary").status, "ok")
            # Only delay and block-weak / power-key locks -> must warn!
            only_gnome = "\n".join(REAL_INHIBIT_SAMPLE.splitlines()[:-1])
            self.assertEqual(check_sleep_guard(make_probe(t, inhibit_out=only_gnome)).status, "warn")
            # Sleep blocked without handle-lid-switch -> warns about LidSwitchIgnoreInhibited!
            sleep_only = REAL_INHIBIT_SAMPLE.replace("sleep:idle:handle-lid-switch", "sleep:idle                  ")
            res_lid = check_sleep_guard(make_probe(t, inhibit_out=sleep_only))
            self.assertEqual(res_lid.status, "warn")
            self.assertIn("handle-lid-switch", res_lid.summary)
            # User-owned lock (uid 1000, not root) -> warns about post-reboot polkit refusal!
            user_lock = REAL_INHIBIT_SAMPLE.replace("golden-stay-awake 0    root", "golden-agent      1000 akhb")
            res_user = check_sleep_guard(make_probe(t, inhibit_out=user_lock))
            self.assertEqual(res_user.status, "warn")
            self.assertIn("not owned by root", res_user.summary)
            # Linger disabled on primary -> warns; on secondary runner (system units) -> ok!
            self.assertEqual(check_sleep_guard(make_probe(t, linger="Linger=no"), "primary").status, "warn")
            self.assertEqual(check_sleep_guard(make_probe(t, linger="Linger=no"), "runner").status, "ok")

    def test_local_role_primary_vs_secondary_runner_split_brain(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            self.assertEqual(check_local_role(make_probe(t, agent_state="active"), "primary").status, "ok")
            self.assertEqual(check_local_role(make_probe(t, agent_state="inactive"), "primary").status, "warn")
            # Secondary runner laptop MUST NOT run golden-agent.service simultaneously
            self.assertEqual(check_local_role(make_probe(t, agent_state="active"), "runner").status, "fail")
            self.assertEqual(check_local_role(make_probe(t, agent_state="inactive"), "runner").status, "ok")
            # Missing terraform or postgresql collection fails
            self.assertEqual(check_local_role(make_probe(t, missing_bins={"terraform"}), "runner").status, "fail")
            self.assertEqual(check_local_role(make_probe(t, collections=""), "runner").status, "fail")

    def test_runner_pool_single_vs_dual_laptop_requirements(self):
        devops = PreflightFakeDevOps()
        self.assertEqual(check_runner_pool(devops, PreflightOptions(min_runners=2)).status, "ok")

        devops.pool_agents = [PoolAgent(id=1, name="golden-7440", status="online", enabled=True)]
        single = check_runner_pool(devops, PreflightOptions(min_runners=1))
        self.assertEqual(single.status, "ok")
        self.assertIn("2nd laptop", single.detail)

        dual_required = check_runner_pool(devops, PreflightOptions(min_runners=2))
        self.assertEqual(dual_required.status, "fail")
        self.assertIn("1/2", dual_required.summary)

    def test_boards_quota_clean_slate_and_cleanup_failed(self):
        cfg = make_config()
        devops = PreflightFakeDevOps()
        res, active = check_boards_quota(cfg, devops, PreflightOptions(clean_slate=True))
        self.assertEqual((res.status, active), ("ok", []))

        devops.add_ticket(177, "Deploy demo", tags=("agent:deployed", "agent:app-demo"))
        res_warn, active = check_boards_quota(cfg, devops, PreflightOptions(clean_slate=False))
        self.assertEqual((res_warn.status, len(active)), ("warn", 1))
        res_clean, _ = check_boards_quota(cfg, devops, PreflightOptions(clean_slate=True))
        self.assertEqual(res_clean.status, "fail")

        devops.add_ticket(178, "Stuck app", tags=("agent:cleanup-failed", "agent:app-stuck"))
        res_stuck, _ = check_boards_quota(cfg, devops, PreflightOptions(clean_slate=False))
        self.assertEqual(res_stuck.status, "fail")

    def test_azure_arm_checks_bootstrap_and_catches_orphan_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = make_config(
                llm_base_url="https://llm.example",
                llm_api_key="super-secret-llm",
            )
            arm_env = {
                "ARM_CLIENT_ID": "cid",
                "ARM_CLIENT_SECRET": "super-secret-arm",
                "ARM_TENANT_ID": "tid",
                "ARM_SUBSCRIPTION_ID": "sid",
            }
            probe = make_probe(t, env=arm_env)

            responses = [
                (200, {"access_token": "oauth-secret-bearer"}),
                (200, {"name": "rg-equipe-golden", "location": "swedencentral"}),
                (
                    200,
                    {
                        "value": [
                            {"type": "Microsoft.Storage/storageAccounts", "name": "sagolden"},
                            {"type": "Microsoft.KeyVault/vaults", "name": "kvgolden"},
                            {"type": "Microsoft.Compute/virtualMachines", "name": "vm-ghost", "tags": {"app": "ghost"}},
                        ]
                    },
                ),
            ]
            queue = list(responses)
            arm_http = HttpClient(
                lambda req, timeout: Response(queue[0][0], {}, json.dumps(queue.pop(0)[1]).encode()),
                retries=0,
            )
            res, secrets = check_azure_arm(cfg, probe, PreflightOptions(), active_tickets=[], http=arm_http)
            self.assertEqual(res.status, "fail")
            self.assertIn("vm-ghost", res.summary)
            self.assertIn("super-secret-arm", secrets)
            self.assertIn("oauth-secret-bearer", secrets)

            # Matching active ticket -> 0 orphans -> ok
            devops = PreflightFakeDevOps()
            devops.add_ticket(177, "Ghost", tags=("agent:deployed", "agent:app-ghost"))
            _, active = check_boards_quota(cfg, devops, PreflightOptions())
            queue = list(responses)
            res_ok, _ = check_azure_arm(cfg, probe, PreflightOptions(), active_tickets=active, http=arm_http)
            self.assertEqual(res_ok.status, "ok")
            self.assertIn("0 orphans", res_ok.summary)


class EndToEndAndRedactionTests(unittest.TestCase):
    def test_full_preflight_passes_and_redacts_secrets_on_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cfg = make_config(
                data_dir=t,
                pat="pat-top-secret",
                llm_base_url="https://llm.example",
                llm_api_key="llm-top-secret",
            )
            probe = make_probe(t, env={"ARM_CLIENT_SECRET": "arm-top-secret"})
            devops = PreflightFakeDevOps()
            good_llm = FakeLlm(Extraction(app_name="Inventaire Prévol", region="Sweden Central", team="golden"))

            results = run_preflight(cfg, PreflightOptions(min_runners=2), probe=probe, devops=devops, llm=good_llm)
            self.assertEqual([r.status for r in results].count("fail"), 0, results)

            # Simulate an LLM error leaking secrets in the exception string
            leaking_llm = FakeLlm(error=LlmFilteredError("blocked key=llm-top-secret pat=pat-top-secret"))
            bad_results = run_preflight(cfg, PreflightOptions(), probe=probe, devops=devops, llm=leaking_llm)
            rendered = json.dumps([r.__dict__ for r in bad_results])
            self.assertNotIn("llm-top-secret", rendered)
            self.assertNotIn("pat-top-secret", rendered)
            self.assertIn("***", rendered)

    def test_cli_json_mode_with_synthetic_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            env_file = t / "synthetic.env"
            env_file.write_text(
                "\n".join(
                    [
                        "AZDO_ORG_URL=https://dev.azure.com/org",
                        "AZDO_PROJECT=equipe-golden",
                        "AZDO_PAT=synthetic-pat",
                        "AZDO_DEPLOY_PIPELINE_ID=1",
                        "AZDO_DESTROY_PIPELINE_ID=2",
                        "AZURE_LOCATION=swedencentral",
                        f"AGENT_DATA_DIR={t}",
                    ]
                ),
                encoding="utf-8",
            )
            env_file.chmod(0o600)

            orig_run = preflight.run_preflight
            try:
                preflight.run_preflight = lambda cfg, opts, **kw: [
                    preflight.CheckResult("config", "ok", "synthetic ok")
                ]
                from io import StringIO
                from unittest.mock import patch

                buf = StringIO()
                with patch.dict(os.environ, {}, clear=False), patch("sys.stdout", buf):
                    rc = main(["--env-file", str(env_file), "--min-runners", "2", "--skip-llm", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(buf.getvalue())
                self.assertTrue(payload["ready"])
                self.assertEqual(payload["minRunners"], 2)
            finally:
                preflight.run_preflight = orig_run


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class RunnerShellScriptTests(unittest.TestCase):
    def test_inhibit_sleep_falls_back_from_lid_to_sleep_to_direct_exec(self):
        script = str(ROOT / "tools" / "inhibit-sleep.sh")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            log = t / "inhibit.log"

            # Case 1: handle-lid-switch denied, idle:sleep allowed
            fake_inhibit = t / "systemd-inhibit"
            fake_inhibit.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{log}"\n'
                'for arg in "$@"; do\n'
                '  case "$arg" in *handle-lid-switch*) exit 1 ;; esac\n'
                "done\n"
                'while [[ "$1" == --* ]]; do shift; done\n'
                'exec "$@"\n',
                encoding="utf-8",
            )
            fake_inhibit.chmod(0o755)
            env = {**os.environ, "PATH": f"{t}{os.pathsep}{os.environ['PATH']}"}
            res = subprocess.run(
                [script, "--who", "test-agent", "echo", "hello-runner"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual((res.returncode, res.stdout.strip()), (0, "hello-runner"))
            calls = log.read_text(encoding="utf-8")
            self.assertIn("idle:sleep:handle-lid-switch", calls)
            self.assertIn("--what=idle:sleep", calls)

            # Case 2: systemd-inhibit completely denied (WSL / headless) -> still runs command!
            fake_inhibit.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            res_wsl = subprocess.run([script, "echo", "still-starts"], env=env, capture_output=True, text=True)
            self.assertEqual((res_wsl.returncode, res_wsl.stdout.strip()), (0, "still-starts"))
            self.assertIn("warning:", res_wsl.stderr)

    def test_install_runner_check_validates_binaries_and_collection(self):
        script = str(ROOT / "tools" / "install-runner.sh")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            for cmd in ("terraform", "ansible-playbook", "git", "curl", "tar", "sha256sum"):
                p = t / cmd
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            py = t / "python3"
            py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
            gal = t / "ansible-galaxy"
            gal.write_text('#!/bin/sh\necho "community.postgresql 3.8.0"\n', encoding="utf-8")
            gal.chmod(0o755)

            env = {"HOME": str(t), "PATH": f"{t}:/bin:/usr/bin"}
            ok = subprocess.run(["bash", script, "--check"], env=env, capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("All pipeline runner prerequisites are ready", ok.stdout)

            gal.write_text('#!/bin/sh\necho "ansible.posix 1.5.0"\n', encoding="utf-8")
            bad = subprocess.run(["bash", script, "--check"], env=env, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("community.postgresql missing", bad.stdout)


if __name__ == "__main__":
    unittest.main()
