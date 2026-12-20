"""Checks on the pipeline scripts, for mistakes that only show up in Azure."""

import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIPELINES = ROOT / "pipelines"

# Stands in for terraform: logs every call, answers `state list` from $FAKE_STATE,
# or fails it like an unreachable backend when $FAKE_STATE_FAILS is set.
FAKE_TERRAFORM = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
if [ "$1 $2" = "state list" ]; then
  if [ -n "${FAKE_STATE_FAILS:-}" ]; then
    echo "Error: Failed to load state: blob unreachable" >&2
    exit 1
  fi
  printf '%s' "${FAKE_STATE:-}"
fi
exit 0
"""


def bash_step(pipeline: str, marker: str) -> str:
    """The script of the `- bash: |` step of a pipeline whose text contains marker."""
    lines = (PIPELINES / pipeline).read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if not re.fullmatch(r"\s*- bash: \|", line):
            continue
        key_indent = line.index("-") + 2
        body = []
        for following in lines[i + 1 :]:
            if following.strip() and len(following) - len(following.lstrip()) <= key_indent:
                break
            body.append(following)
        script = textwrap.dedent("\n".join(body))
        if marker in script:
            return script.replace("$(Build.SourcesDirectory)", str(ROOT))
    raise AssertionError(f"no bash step with {marker!r} in {pipeline}")


# `check && echo ok` under `set -e`: when check fails, set -e ignores it (the
# failure is on the left of &&) and the script goes on, so the job passes.
SWALLOWED_CHECK = re.compile(r"^\s*(retry|curl|python3|terraform|ansible-playbook)\b[^#\n]*&&\s*echo\b")
SUBSTITUTION_IN_TEST = re.compile(r"\[\[?[^]#\n]*\"?\$\((retry|curl|python3|terraform|az|ansible|jq)\b")


class PipelineScriptTests(unittest.TestCase):
    def test_no_check_is_followed_by_and_echo(self):
        offenders = [
            f"{path.name}:{number}: {line.strip()}"
            for path in sorted(PIPELINES.rglob("*.yml"))
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            if SWALLOWED_CHECK.search(line)
        ]
        self.assertEqual(offenders, [], "use `check || fail ...` then `echo ok` on its own line")

    def test_no_command_substitution_inside_a_test(self):
        # `[ -z "$(terraform state list)" ]`: a failed command gives empty output and
        # set -e never sees the failure. Assign it first: `x="$(cmd)"` fails the step.
        offenders = [
            f"{path.name}:{number}: {line.strip()}"
            for path in sorted(PIPELINES.rglob("*.yml"))
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
            if SUBSTITUTION_IN_TEST.search(line)
        ]
        self.assertEqual(offenders, [], 'read the output first: `x="$(cmd)"`, then test "$x"')

    def test_every_destroy_checks_who_owns_the_state(self):
        for name in ("deploy.yml", "destroy.yml"):
            lines = (PIPELINES / name).read_text(encoding="utf-8").splitlines()
            destroys = [i for i, line in enumerate(lines) if "terraform destroy -input=false" in line]
            self.assertTrue(destroys, name)
            for i in destroys:
                script = "\n".join(lines[max(0, i - 15) : i])
                self.assertIn('tools/state_owner.py" --ticket', script, f"{name}:{i + 1}")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class DestroyScriptTests(unittest.TestCase):
    """Runs the real destroy step of destroy.yml against a fake terraform."""

    def run_destroy(self, **env):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "terraform"
            fake.write_text(FAKE_TERRAFORM)
            fake.chmod(0o755)
            log = Path(tmp) / "calls.log"
            log.touch()
            result = subprocess.run(
                ["bash", "-c", bash_step("destroy.yml", "terraform destroy -input=false")],
                env={
                    "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_LOG": str(log),
                    "APP_SLUG": "inventaire",
                    "TICKET_ID": "0",
                    **env,
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            return result, log.read_text().splitlines()

    def test_state_read_failure_fails_the_job_and_destroys_nothing(self):
        result, calls = self.run_destroy(FAKE_STATE_FAILS="1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("Nothing to destroy", result.stdout)
        self.assertIn("Cannot read apps/inventaire.tfstate", result.stdout)
        self.assertEqual(calls, ["state list"])

    def test_empty_state_succeeds_without_destroying(self):
        result, calls = self.run_destroy(FAKE_STATE="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Nothing to destroy for inventaire", result.stdout)
        self.assertEqual(calls, ["state list"])

    def test_existing_resources_are_destroyed(self):
        result, calls = self.run_destroy(FAKE_STATE="azurerm_linux_virtual_machine.front\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["state list", "destroy -input=false -auto-approve"])


class ConftestInstallTests(unittest.TestCase):
    def test_conftest_install_refuses_a_wrong_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_curl = Path(tmp) / "curl"
            # Writes whatever file it is asked for: the checksum cannot match.
            fake_curl.write_text('#!/bin/sh\nwhile [ "$1" != "-o" ]; do shift; done\necho tampered > "$2"\n')
            fake_curl.chmod(0o755)
            script = (
                bash_step("templates/conftest.yml", "conftest_")
                .replace("$(Agent.ToolsDirectory)", f"{tmp}/tools")
                .replace("$(Agent.TempDirectory)", tmp)
            )
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "CONFTEST_VERSION": "0.71.1",
                "CONFTEST_SHA256": "c3f6b2a753bd56e377a1e51a95ae3e057f926f2e9139f7d5b5dfbbaf810f7985",
            }
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(tmp) / "tools/conftest/0.71.1/conftest").exists())


class PolicyGateTests(unittest.TestCase):
    """deploy.yml: plan, then conftest on that plan, then apply exactly that plan."""

    def setUp(self):
        self.text = (PIPELINES / "deploy.yml").read_text(encoding="utf-8")

    def test_only_the_checked_plan_is_applied(self):
        plan = self.text.index("terraform plan -input=false -out=tfplan")
        check = self.text.index("conftest test --no-color --policy")
        apply = self.text.index("terraform apply -input=false tfplan")
        self.assertLess(plan, check)
        self.assertLess(check, apply)
        self.assertNotIn("terraform apply -input=false -auto-approve", self.text)

    def run_policy_step(self, conftest_exit: int) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "conftest"
            fake.write_text(f'#!/bin/sh\necho "$*" > "{tmp}/args"\nexit {conftest_exit}\n', encoding="utf-8")
            fake.chmod(0o755)
            script = bash_step("deploy.yml", "conftest test").replace("$(Agent.TempDirectory)", tmp)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            self.args = (Path(tmp) / "args").read_text(encoding="utf-8")
            return result

    def test_a_denied_plan_fails_the_step(self):
        self.assertNotEqual(self.run_policy_step(1).returncode, 0)
        self.assertIn("/policy/terraform", self.args)
        self.assertIn("plan.json", self.args)

    def test_a_compliant_plan_passes(self):
        self.assertEqual(self.run_policy_step(0).returncode, 0)

    def test_app_name_with_quotes_does_not_crash_plan_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_tf = Path(tmp) / "terraform"
            out_file = Path(tmp) / "env.txt"
            fake_tf.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "plan" ]; then\n'
                f'  printf "%s|%s" "$TF_VAR_location" "$TF_VAR_app_name" > "{out_file}"\n'
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_tf.chmod(0o755)
            script = bash_step("deploy.yml", "terraform plan -input=false -out=tfplan").replace(
                "$(Agent.TempDirectory)", tmp
            )
            env = {
                **os.environ,
                "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                "LOCATION": "  swedencentral  ",
                "APP_NAME": '  L\'inventaire "RH"  ',
            }
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out_file.read_text(encoding="utf-8"), 'swedencentral|L\'inventaire "RH"')


if __name__ == "__main__":
    unittest.main()
