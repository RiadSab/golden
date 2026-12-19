import json
import subprocess
import sys
import unittest
from pathlib import Path

from tools.state_owner import ticket_owners

SCRIPT = Path(__file__).resolve().parents[1] / "state_owner.py"


def state(*resources, child=()):
    return {
        "format_version": "1.0",
        "values": {
            "root_module": {
                "resources": list(resources),
                "child_modules": [{"address": "module.app", "resources": list(child)}] if child else [],
            }
        },
    }


def managed(ticket, address="azurerm_key_vault_secret.db_password", **values):
    return {"address": address, "mode": "managed", "values": {"tags": {"ticket": ticket, "team": "golden"}, **values}}


class OwnerTests(unittest.TestCase):
    def test_tags_of_root_and_child_modules(self):
        s = state(managed("7"), child=[managed("7", "module.app.azurerm_linux_virtual_machine.this")])
        self.assertEqual(ticket_owners(s), {"7"})

    def test_data_sources_and_untagged_resources_are_ignored(self):
        data = {"address": "data.azurerm_resource_group.rg", "mode": "data", "values": {"tags": {"ticket": "1"}}}
        untagged = {"address": "tls_private_key.ssh", "mode": "managed", "values": {"algorithm": "RSA"}}
        self.assertEqual(ticket_owners(state(data, untagged)), set())

    def test_empty_state(self):
        self.assertEqual(ticket_owners({"format_version": "1.0"}), set())


class CommandTests(unittest.TestCase):
    def run_script(self, ticket, payload):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--ticket", ticket], input=text, capture_output=True, text=True, check=False
        )

    def test_same_ticket_or_empty_state_is_allowed(self):
        self.assertEqual(self.run_script("7", state(managed("7"))).returncode, 0)
        self.assertEqual(self.run_script("7", {"format_version": "1.0"}).returncode, 0)

    def test_other_ticket_is_refused_and_named(self):
        result = self.run_script("8", state(managed("7")))
        self.assertEqual(result.returncode, 1)
        self.assertIn("ticket(s) 7", result.stdout)

    def test_secrets_of_the_state_are_never_printed(self):
        secret = "s3cret-db-password-value"
        result = self.run_script("8", state(managed("7", value=secret)))
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_garbage_input_is_an_error_not_a_free_state(self):
        self.assertEqual(self.run_script("7", "not json").returncode, 2)
        self.assertEqual(self.run_script("7", {"values": {}}).returncode, 2)


if __name__ == "__main__":
    unittest.main()
