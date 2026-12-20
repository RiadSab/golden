import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.tf_to_ansible import build

SCRIPT = Path(__file__).resolve().parents[1] / "tf_to_ansible.py"

OUTPUTS = {
    "public_ip": {"value": "20.1.2.3"},
    "fqdn": {"value": "golden-inventaire.swedencentral.cloudapp.azure.com"},
    "admin_username": {"value": "azureuser"},
    "api_port": {"value": 8000},
    "db_password": {"value": "s3cret-password-value-1234", "sensitive": True},
}


class BuildTests(unittest.TestCase):
    def test_inventory_and_vars(self):
        inventory, variables = build(OUTPUTS, {"APP_SLUG": "inventaire", "APP_NAME": "Inventaire"}, Path("/w"))
        self.assertIn("20.1.2.3 ansible_user=azureuser ansible_ssh_private_key_file=/w/id", inventory)
        self.assertIn("StrictHostKeyChecking=accept-new", inventory)
        self.assertIn("UserKnownHostsFile=/w/known_hosts", inventory)
        self.assertEqual(variables["public_host"], "20.1.2.3")
        self.assertEqual(variables["app_name"], "Inventaire")
        self.assertEqual(variables["db_password"], "s3cret-password-value-1234")

    def test_whitespace_app_name_falls_back_to_slug(self):
        _, variables = build(OUTPUTS, {"APP_SLUG": "inventaire", "APP_NAME": "   "}, Path("/w"))
        self.assertEqual(variables["app_name"], "inventaire")

    def test_app_name_trims_whitespace_and_keeps_quotes(self):
        _, variables = build(OUTPUTS, {"APP_SLUG": "inventaire", "APP_NAME": "  L'inventaire RH  "}, Path("/w"))
        self.assertEqual(variables["app_name"], "L'inventaire RH")

    def test_rejects_bad_slug_and_bad_ip(self):
        with self.assertRaises(SystemExit):
            build(OUTPUTS, {"APP_SLUG": "Bad Slug!"}, Path("/w"))
        with self.assertRaises(SystemExit):
            build({**OUTPUTS, "public_ip": {"value": "1.2.3.4; rm -rf /"}}, {"APP_SLUG": "inventaire"}, Path("/w"))


class ScriptTests(unittest.TestCase):
    def test_files_are_private_and_secret_is_not_printed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "ansible"
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(work)],
                input=json.dumps(OUTPUTS),
                capture_output=True,
                text=True,
                env={**os.environ, "APP_SLUG": "inventaire"},
                check=True,
            )
            self.assertNotIn("s3cret", proc.stdout + proc.stderr)
            for name in ("inventory.ini", "vars.json"):
                mode = stat.S_IMODE((work / name).stat().st_mode)
                self.assertEqual(mode, 0o600, name)
            self.assertEqual(stat.S_IMODE(work.stat().st_mode), 0o700)


if __name__ == "__main__":
    unittest.main()
