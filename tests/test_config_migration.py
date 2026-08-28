from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from tools import config_utils
from tools.migrate_config import migrate
from web.config import merge_saved_secrets, redact


class ConfigMigrationTests(unittest.TestCase):
    def test_migrate_builds_nested_sections(self):
        proxy = {
            "base_url": "https://proxy.test",
            "impersonate": "chrome116",
            "proxy": "http://127.0.0.1:7897",
            "proxy_pool": {"enabled": False, "file": "data/proxies.txt"},
            "email_verification": {
                "provider": "microsoft",
                "manual_code": "",
                "microsoft": {"api_key": "proxy-mail-key"},
            },
        }
        bit = {
            "impersonate": "chrome146",
            "browser": {"timeout": 180},
            "llm": {"api_key": "bit-llm-key"},
            "email_verification": {
                "provider": "cloud_mail",
                "cloud_mail": {"admin_email": "admin@example.test"},
            },
        }
        unified = migrate(proxy, bit)
        self.assertIn("server", unified)
        self.assertIn("common", unified)
        self.assertEqual(set(unified["apps"]), {"proxyscrape", "bitdeer"})
        self.assertEqual(unified["common"]["impersonate"], "chrome116")
        self.assertEqual(unified["apps"]["bitdeer"]["browser"]["timeout"], 180)

    def test_flatten_app_config_merges_common_and_app(self):
        unified = {
            "server": {},
            "common": {"timeout": 60, "proxy_pool": {"enabled": False, "file": "data/proxies.txt"}},
            "apps": {"bitdeer": {"timeout": 180, "llm": {"api_key": ""}}},
        }
        flat = config_utils.flatten_app_config(unified, "bitdeer")
        self.assertEqual(flat["timeout"], 180)
        self.assertTrue(Path(flat["proxy_pool"]["file"]).name == "proxies.txt")

    def test_missing_config_message_mentions_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.yaml"
            with self.assertRaises(FileNotFoundError) as ctx:
                config_utils.load_yaml(missing)
            self.assertIn("config.example.yaml", str(ctx.exception))

    def test_secret_keys_can_be_preserved_on_settings_save(self):
        old = {"apps": {"bitdeer": {"llm": {"api_key": "secret-old"}}}}
        new = {"apps": {"bitdeer": {"llm": {"api_key": "__KEEP__"}}}}
        merged = merge_saved_secrets(new, old)
        self.assertEqual(merged["apps"]["bitdeer"]["llm"]["api_key"], "secret-old")

    def test_redact_does_not_emit_secret_values(self):
        data = {"apps": {"bitdeer": {"llm": {"api_key": "secret-abc", "model": "model-x"}}}}
        redacted = redact(data)
        text = yaml.safe_dump(redacted, allow_unicode=True)
        self.assertNotIn("secret-abc", text)
        self.assertIn("__KEEP__", text)
        self.assertEqual(redacted["apps"]["bitdeer"]["llm"]["model"], "model-x")


if __name__ == "__main__":
    unittest.main()
