from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from shared.core.proxy_pool import ProxyPool, ProxyPoolExpiredError


class ProxyPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.proxy_file = Path(self.temp_dir.name) / "proxies.txt"
        self.proxy_file.write_text(
            "\n".join(
                [
                    "# comment",
                    "http://user:pass@127.0.0.1:8001",
                    "127.0.0.1:8002",
                    "http://user:pass@127.0.0.1:8001",
                    "invalid-line",
                ]
            ),
            encoding="utf-8",
        )
        self.now = datetime(2026, 8, 8, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_pool(self, **kwargs) -> ProxyPool:
        return ProxyPool(
            self.proxy_file,
            created_at="2026-08-02T00:00:00Z",
            now=lambda: self.now,
            **kwargs,
        )

    def test_loads_deduplicates_and_rotates(self) -> None:
        pool = self.make_pool()

        first = pool.acquire()
        second = pool.acquire()
        third = pool.acquire()

        self.assertEqual(pool.total_count, 2)
        self.assertNotEqual(first.url, second.url)
        self.assertEqual(first.url, third.url)
        self.assertEqual(second.url, "http://127.0.0.1:8002")

    def test_expiration_is_checked_at_seven_day_boundary(self) -> None:
        self.now = datetime(2026, 8, 9, tzinfo=timezone.utc)

        with self.assertRaisesRegex(ProxyPoolExpiredError, "代理池已过期"):
            self.make_pool()

    def test_failed_proxy_is_removed_without_direct_fallback(self) -> None:
        pool = self.make_pool(max_failures=1, cooldown_seconds=0)
        failed = pool.acquire()

        pool.report_failure(failed, reason="unit test")

        self.assertEqual(pool.available_count, 1)
        self.assertNotEqual(pool.acquire().url, failed.url)

    def test_playwright_proxy_keeps_credentials_separate(self) -> None:
        pool = self.make_pool()
        proxy = pool.acquire()

        options = pool.to_playwright_proxy(proxy)

        self.assertEqual(options["server"], "http://127.0.0.1:8001")
        self.assertEqual(options["username"], "user")
        self.assertEqual(options["password"], "pass")


if __name__ == "__main__":
    unittest.main()
