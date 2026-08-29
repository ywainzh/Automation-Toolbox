from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

import yaml

from apps.grok import main as grok_main
from apps.grok.services.register_flow import RegisteredAccount
from apps.grok.utils.profile import (
    build_profile,
    generate_email_local_part,
    generate_password,
)


class DeepGetTests(unittest.TestCase):
    def test_reads_nested_value(self):
        cfg = {"browser": {"headless": True}}
        self.assertTrue(grok_main._deep_get(cfg, "browser.headless"))

    def test_returns_default_for_missing_path(self):
        self.assertEqual(grok_main._deep_get({}, "a.b.c", "fallback"), "fallback")

    def test_returns_default_when_branch_is_not_dict(self):
        cfg = {"browser": "nope"}
        self.assertEqual(grok_main._deep_get(cfg, "browser.headless", 7), 7)


class LoadConfigTests(unittest.TestCase):
    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            grok_main._load_config(os.path.join(tempfile.gettempdir(), "nope-grok.yaml"))

    def test_reads_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump({"output": {"dir": "out"}}, f)
            self.assertEqual(grok_main._load_config(path)["output"]["dir"], "out")


class SaveAccountTests(unittest.TestCase):
    def test_writes_jsonl_and_txt_into_dated_dir(self):
        account = RegisteredAccount(
            email="a@b.com", password="Pw1", sso="jwt",
            given_name="Neo", family_name="Lin",
        )
        with tempfile.TemporaryDirectory() as tmp:
            grok_main._save_account(account, tmp)
            days = os.listdir(tmp)
            self.assertEqual(len(days), 1)
            out = os.path.join(tmp, days[0])

            with open(os.path.join(out, "accounts.jsonl"), encoding="utf-8") as f:
                record = json.loads(f.read().strip())
            self.assertEqual(record["sso"], "jwt")
            self.assertEqual(record["name"], "Neo Lin")

            with open(os.path.join(out, "accounts.txt"), encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "a@b.com----Pw1----jwt")

    def test_appends_second_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(2):
                grok_main._save_account(
                    RegisteredAccount(email=f"a{i}@b.com", password="P", sso="s"), tmp
                )
            out = os.path.join(tmp, os.listdir(tmp)[0])
            with open(os.path.join(out, "accounts.txt"), encoding="utf-8") as f:
                self.assertEqual(len(f.read().strip().splitlines()), 2)


class CreateCloudEmailTests(unittest.TestCase):
    def test_raises_without_domains(self):
        with self.assertRaises(RuntimeError):
            grok_main._create_cloud_email(
                cloud_provider=mock.Mock(), available_domains=[], logger=mock.Mock()
            )

    def test_retries_then_succeeds(self):
        provider = mock.Mock()
        provider.create_account.side_effect = [
            RuntimeError("boom"),
            mock.Mock(email="x@d.com"),
        ]
        email = grok_main._create_cloud_email(
            cloud_provider=provider, available_domains=["d.com"], logger=mock.Mock()
        )
        self.assertEqual(email, "x@d.com")
        self.assertEqual(provider.create_account.call_count, 2)

    def test_gives_up_after_three_attempts(self):
        provider = mock.Mock()
        provider.create_account.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            grok_main._create_cloud_email(
                cloud_provider=provider, available_domains=["d.com"], logger=mock.Mock()
            )
        self.assertEqual(provider.create_account.call_count, 3)


class MainTests(unittest.TestCase):
    def _config(self, tmp: str) -> str:
        path = os.path.join(tmp, "c.yaml")
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                {
                    "email_verification": {"cloud_mail": {"available_domains": ["d.com"]}},
                    "output": {"dir": os.path.join(tmp, "out")},
                },
                f,
            )
        return path

    def test_fails_without_available_domains(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.yaml")
            with open(path, "w", encoding="utf-8") as f:
                yaml.safe_dump({}, f)
            self.assertEqual(grok_main.main(["--config", path]), 1)

    def test_runs_requested_count_serially(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp)
            with mock.patch.object(
                grok_main, "_run_one_registration", return_value=True
            ) as run:
                self.assertEqual(grok_main.main(["--config", path, "--count", "3"]), 0)
            self.assertEqual([c.args[0] for c in run.call_args_list], [1, 2, 3])

    def test_returns_one_when_any_registration_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp)
            with mock.patch.object(
                grok_main, "_run_one_registration", side_effect=[True, False]
            ):
                self.assertEqual(grok_main.main(["--config", path, "--count", "2"]), 1)

    def test_rejects_non_positive_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._config(tmp)
            with self.assertRaises(SystemExit):
                grok_main.main(["--config", path, "--count", "0"])


class RunOneRegistrationTests(unittest.TestCase):
    def _cfg(self, tmp: str) -> dict:
        return {"output": {"dir": os.path.join(tmp, "out")}, "proxy": ""}

    def test_saves_account_and_closes_mail_client(self):
        account = RegisteredAccount(email="a@b.com", password="P", sso="jwt")
        provider = mock.Mock()
        flow = mock.Mock()
        flow.run.return_value = account
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(grok_main, "_build_cloud_provider", return_value=provider), \
                mock.patch.object(grok_main, "_create_cloud_email", return_value="a@b.com"), \
                mock.patch.object(grok_main, "_build_flow", return_value=flow):
            ok = grok_main._run_one_registration(
                1,
                args=mock.Mock(password="Pw1"),
                cfg=self._cfg(tmp),
                available_domains=["d.com"],
            )
            self.assertTrue(ok)
            out = os.path.join(tmp, "out")
            day = os.path.join(out, os.listdir(out)[0])
            self.assertTrue(os.path.isfile(os.path.join(day, "accounts.txt")))
        provider.http_client.close.assert_called_once()

    def test_failure_returns_false_and_still_closes_client(self):
        provider = mock.Mock()
        flow = mock.Mock()
        flow.run.side_effect = RuntimeError("boom")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(grok_main, "_build_cloud_provider", return_value=provider), \
                mock.patch.object(grok_main, "_create_cloud_email", return_value="a@b.com"), \
                mock.patch.object(grok_main, "_build_flow", return_value=flow):
            ok = grok_main._run_one_registration(
                1,
                args=mock.Mock(password=""),
                cfg=self._cfg(tmp),
                available_domains=["d.com"],
            )
        self.assertFalse(ok)
        provider.http_client.close.assert_called_once()


class ProfileTests(unittest.TestCase):
    def test_email_local_part_is_name_plus_digits(self):
        for _ in range(20):
            value = generate_email_local_part()
            self.assertTrue(value.isalnum())
            self.assertTrue(value[0].isalpha())
            self.assertIn(len(value) - len(value.rstrip("0123456789")), (3, 4))

    def test_build_profile_returns_two_names(self):
        given, family = build_profile()
        self.assertTrue(given and family)

    def test_password_meets_strength_requirements(self):
        for _ in range(20):
            pw = generate_password(min_length=16)
            self.assertGreaterEqual(len(pw), 16)
            self.assertTrue(any(c.islower() for c in pw))
            self.assertTrue(any(c.isupper() for c in pw))
            self.assertTrue(any(c.isdigit() for c in pw))
            self.assertTrue(any(c in "!@#$%^&*?" for c in pw))

    def test_password_without_special_chars(self):
        pw = generate_password(min_length=12, include_special=False)
        self.assertGreaterEqual(len(pw), 12)
        self.assertTrue(pw.isalnum())


if __name__ == "__main__":
    unittest.main()
