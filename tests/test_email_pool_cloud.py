from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from apps.proxyscrape.core.email_pool import EmailPool, EmailPoolEmptyError
from shared.models.mail import EmailAccount


def account(email, primary="", source=None):
    acc = EmailAccount(
        email=email,
        row_type="primary",
        primary_account=primary or email,
        aliases=[],
    )
    return acc


class UpsertSourceTests(unittest.TestCase):
    def test_upsert_with_source(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@0222999.xyz")], source="cloud_mail")
            self.assertEqual(pool.source_of("a@0222999.xyz"), "cloud_mail")
            self.assertEqual(pool.status("a@0222999.xyz"), "unused")

    def test_default_source_is_microsoft(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@outlook.com")])
            self.assertEqual(pool.source_of("a@outlook.com"), "microsoft")

    def test_upsert_preserves_source_of_existing(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("a@0222999.xyz")], source="cloud_mail")
            pool.upsert_accounts([account("a@0222999.xyz")], source="cloud_mail")
            self.assertEqual(pool.source_of("a@0222999.xyz"), "cloud_mail")
            self.assertEqual(pool.total_count, 1)


class LoadCompatibilityTests(unittest.TestCase):
    def test_load_old_record_defaults_to_microsoft(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pool.json"
            # 旧格式：无 source 字段
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "emails": [
                            {
                                "email": "a@outlook.com",
                                "primary": "a@outlook.com",
                                "status": "unused",
                                "failure_count": 0,
                                "created_at": "2026-08-15T00:00:00Z",
                                "used_at": None,
                                "last_error": "",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            pool = EmailPool(path)
            pool.load()
            self.assertEqual(pool.source_of("a@outlook.com"), "microsoft")


class AcquirePriorityTests(unittest.TestCase):
    def test_microsoft_preferred_over_cloud(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("c1@0222999.xyz")], source="cloud_mail")
            pool.upsert_accounts([account("m1@outlook.com")], source="microsoft")
            # 微软优先
            self.assertEqual(pool.acquire(), "m1@outlook.com")
            self.assertEqual(pool.acquire(), "c1@0222999.xyz")
            with self.assertRaises(EmailPoolEmptyError):
                pool.acquire()

    def test_acquire_entry_returns_source(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("c1@0222999.xyz")], source="cloud_mail")
            email, source = pool.acquire_entry()
            self.assertEqual(email, "c1@0222999.xyz")
            self.assertEqual(source, "cloud_mail")

    def test_cloud_used_then_microsoft_remains(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("c1@0222999.xyz")], source="cloud_mail")
            pool.upsert_accounts([account("m1@outlook.com")], source="microsoft")
            pool.mark_used("m1@outlook.com")
            # 微软已 used，取 Cloud
            self.assertEqual(pool.acquire(), "c1@0222999.xyz")


class SourceStatsTests(unittest.TestCase):
    def test_counts_by_source(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("m1@outlook.com"), account("m2@outlook.com")], source="microsoft")
            pool.upsert_accounts([account("c1@0222999.xyz")], source="cloud_mail")
            pool.mark_used("m1@outlook.com")
            stats = pool.counts_by_source()
            self.assertEqual(stats["microsoft"], {"total": 2, "unused": 1})
            self.assertEqual(stats["cloud_mail"], {"total": 1, "unused": 1})

    def test_unused_by_source(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("m1@outlook.com")], source="microsoft")
            pool.upsert_accounts([account("c1@0222999.xyz")], source="cloud_mail")
            self.assertEqual(pool.unused_by_source("microsoft"), 1)
            self.assertEqual(pool.unused_by_source("cloud_mail"), 1)
            pool.mark_used("m1@outlook.com")
            self.assertEqual(pool.unused_by_source("microsoft"), 0)

    def test_has_source(self):
        with tempfile.TemporaryDirectory() as d:
            pool = EmailPool(Path(d) / "pool.json")
            pool.load()
            pool.upsert_accounts([account("m1@outlook.com")], source="microsoft")
            self.assertTrue(pool.has_source("microsoft"))
            self.assertFalse(pool.has_source("cloud_mail"))


if __name__ == "__main__":
    unittest.main()