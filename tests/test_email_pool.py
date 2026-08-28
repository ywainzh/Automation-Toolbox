from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from apps.proxyscrape.core.email_pool import EmailPool, EmailPoolEmptyError
from shared.models.mail import EmailAccount


def account(email, primary="", row_type="primary"):
    return EmailAccount(
        email=email,
        row_type=row_type,
        primary_account=primary or email,
        aliases=[],
    )


class EmailPoolLoadSaveTests(unittest.TestCase):
    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            pool = EmailPool(path)
            pool.load()
            pool.upsert_accounts([account("A@outlook.com"), account("b@outlook.com")])
            pool.save()

            pool2 = EmailPool(path)
            pool2.load()
            self.assertEqual(pool2.total_count, 2)
            self.assertEqual(pool2.status("a@outlook.com"), "unused")

    def test_missing_file_is_empty_pool(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "nope.json")
            pool.load()
            self.assertEqual(pool.total_count, 0)
            with self.assertRaises(EmailPoolEmptyError):
                pool.acquire()

    def test_corrupt_file_raises(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            path.write_text("not json{", encoding="utf-8")
            pool = EmailPool(path)
            with self.assertRaises(Exception):
                pool.load()


class EmailPoolUpsertTests(unittest.TestCase):
    def test_upsert_preserves_existing_status(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("A@outlook.com")])
            pool.mark_used("a@outlook.com")
            # 再次拉取同一账号，不应覆盖 used 状态
            pool.upsert_accounts([account("a@outlook.com"), account("c@outlook.com")])
            self.assertEqual(pool.status("a@outlook.com"), "used")
            self.assertEqual(pool.total_count, 2)
            self.assertEqual(pool.unused_count, 1)


class EmailPoolAcquireTests(unittest.TestCase):
    def test_acquire_skips_used(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com"), account("b@outlook.com")])
            pool.mark_used("a@outlook.com")
            self.assertEqual(pool.acquire(), "b@outlook.com")
            self.assertEqual(pool.status("b@outlook.com"), "in_progress")

    def test_acquire_prefers_unused_over_failed(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com"), account("b@outlook.com")])
            pool.mark_failed("a@outlook.com", reason="turnstile")
            self.assertEqual(pool.acquire(), "b@outlook.com")

    def test_failed_below_threshold_retryable(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json", max_failures=2)
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            pool.mark_failed("a@outlook.com", reason="network")
            self.assertEqual(pool.acquire(), "a@outlook.com")  # failed(fc=1) < 2

    def test_failed_at_threshold_becomes_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json", max_failures=2)
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            pool.mark_failed("a@outlook.com", reason="1")
            pool.mark_failed("a@outlook.com", reason="2")
            self.assertEqual(pool.status("a@outlook.com"), "skipped")
            with self.assertRaises(EmailPoolEmptyError):
                pool.acquire()

    def test_empty_pool_raises_with_counts(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            pool.mark_used("a@outlook.com")
            with self.assertRaises(EmailPoolEmptyError) as ctx:
                pool.acquire()
            self.assertIn("used 1", str(ctx.exception))

    def test_mark_used_after_acquire_prevents_reacquire(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            email = pool.acquire()
            self.assertEqual(email, "a@outlook.com")
            pool.mark_used(email)
            with self.assertRaises(EmailPoolEmptyError):
                pool.acquire()

    def test_mark_used_saves_password(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            pool = EmailPool(path)
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            pool.mark_used("a@outlook.com", password="Xx123456!@#xyz")
            pool.save()

            pool2 = EmailPool(path)
            pool2.load()
            self.assertEqual(pool2.status("a@outlook.com"), "used")
            with open(path, encoding="utf-8") as f:
                entry = next(
                    e for e in json.load(f)["emails"]
                    if e["email"] == "a@outlook.com"
                )
            self.assertEqual(entry["password"], "Xx123456!@#xyz")

    def test_mark_used_without_password_leaves_no_field(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            pool.mark_used("a@outlook.com")
            self.assertNotIn("password", pool._entries["a@outlook.com"])


if __name__ == "__main__":
    unittest.main()
