import base64
import logging
import sys
import tempfile
import unittest
from pathlib import Path

from agent.config import ConfigError, load_config, parse_dotenv
from agent.logs import JsonFormatter, RedactingFilter

BASE = {
    "AZDO_ORG_URL": "https://dev.azure.com/org/",
    "AZDO_PROJECT": "equipe-golden",
    "AZDO_PAT": "pat-secret-value",
    "AZDO_DEPLOY_PIPELINE_ID": "12",
    "AZURE_LOCATION": "Sweden Central",
}


class ConfigTests(unittest.TestCase):
    def test_parse_dotenv(self):
        values = parse_dotenv("# c\nA=1\nexport B=\"two words\"\nC='x'\n\nbroken line\nD=a=b\n")
        self.assertEqual(values, {"A": "1", "B": "two words", "C": "x", "D": "a=b"})

    def test_minimal_config_and_normalization(self):
        cfg = load_config(env=dict(BASE), dotenv_path=None)
        self.assertEqual(cfg.org_url, "https://dev.azure.com/org")
        self.assertEqual(cfg.azure_location, "swedencentral")
        self.assertEqual(cfg.deploy_pipeline_id, 12)
        self.assertIsNone(cfg.destroy_pipeline_id)
        self.assertFalse(cfg.llm_enabled)
        self.assertEqual(cfg.max_apps, 2)

    def test_agent_identity_ids(self):
        self.assertEqual(load_config(env=dict(BASE), dotenv_path=None).agent_identity_ids, ())
        cfg = load_config(env={**BASE, "AGENT_IDENTITY_IDS": " id-a , id-b,"}, dotenv_path=None)
        self.assertEqual(cfg.agent_identity_ids, ("id-a", "id-b"))

    def test_missing_required_settings_are_listed(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(env={}, dotenv_path=None)
        self.assertIn("AZDO_PAT", str(ctx.exception))

    def test_invalid_values(self):
        for key, value in (("AZDO_DEPLOY_PIPELINE_ID", "abc"), ("AGENT_DRY_RUN", "maybe"), ("LLM_AUTH_STYLE", "x")):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                load_config(env={**BASE, key: value}, dotenv_path=None)

    def test_environment_wins_over_dotenv(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("AGENT_POLL_SECONDS=60\nAGENT_MAX_APPS=5\n")
            cfg = load_config(env={**BASE, "AGENT_POLL_SECONDS": "45"}, dotenv_path=path)
        self.assertEqual((cfg.poll_seconds, cfg.max_apps), (45, 5))

    def test_secrets_are_not_in_repr(self):
        cfg = load_config(env={**BASE, "LLM_API_KEY": "llm-secret-key", "LLM_BASE_URL": "https://x"}, dotenv_path=None)
        self.assertNotIn("pat-secret-value", repr(cfg))
        self.assertNotIn("llm-secret-key", repr(cfg))
        self.assertTrue(cfg.llm_enabled)

    def test_log_filter_redacts_secrets(self):
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "token=%s", ("pat-secret-value",), None)
        RedactingFilter(("pat-secret-value",)).filter(record)
        self.assertEqual(record.getMessage(), "token=***")

    def test_json_formatter_redacts_extra_traceback_and_base64_pat(self):
        cfg = load_config(env={**BASE, "LLM_API_KEY": "llm-secret-key", "LLM_BASE_URL": "https://x"}, dotenv_path=None)
        b64_pat = base64.b64encode(b":pat-secret-value").decode()
        self.assertIn(b64_pat, cfg.secrets)

        formatter = JsonFormatter(cfg.secrets)
        try:
            raise RuntimeError(f"auth header Basic {b64_pat} failed")
        except RuntimeError:
            exc_info = sys.exc_info()
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), exc_info)
        record.data = {"detail": "key=llm-secret-key", "raw": "pat-secret-value"}
        rendered = formatter.format(record)
        self.assertNotIn("pat-secret-value", rendered)
        self.assertNotIn("llm-secret-key", rendered)
        self.assertNotIn(b64_pat, rendered)
        self.assertIn("***", rendered)


if __name__ == "__main__":
    unittest.main()
