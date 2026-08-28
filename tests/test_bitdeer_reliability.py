from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from shared.core.proxy_pool import ProxyPool, ProxyPoolUnavailableError
from shared.providers.email_verification.cloud_mail import CloudMailProvider
from apps.bitdeer.services.register_flow import FlowError, RegisterFlow


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class ReliabilityTests(unittest.TestCase):
    def test_mail_timeout_closes_browser_context(self) -> None:
        class Browser:
            exited = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.exited = True

            def send_code(self, *, email):
                return []

        class Codes:
            def wait_for_code(self, **_kwargs):
                raise TimeoutError("late")

        browser = Browser()
        flow = RegisterFlow(
            api=SimpleNamespace(), browser=browser,
            code_provider=Codes(), code_timeout=0.01,
        )
        with self.assertRaisesRegex(FlowError, "接码超时"):
            flow.run(email="test@example.com", password="pw")
        self.assertTrue(browser.exited)

    def test_mail_timeout_sleeps_only_for_remaining_budget(self) -> None:
        clock = _Clock()
        provider = CloudMailProvider(
            http_client=object(), poll_interval=5,
            monotonic=clock.monotonic, sleep=clock.sleep,
        )
        provider._fetch_messages = lambda _email: []
        with self.assertRaisesRegex(TimeoutError, "接码超时"):
            provider.wait_for_code(email="test@example.com", timeout=12)
        self.assertEqual(clock.sleeps, [5, 5, 2])
        self.assertEqual(clock.now, 12)

    def test_proxy_leases_are_unique_and_reusable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proxies.txt"
            path.write_text("127.0.0.1:8001\n127.0.0.1:8002\n", encoding="utf-8")
            pool = ProxyPool(path, validity_days=1)
            first = pool.acquire_lease()
            second = pool.acquire_lease()
            self.assertNotEqual(first.url, second.url)
            with self.assertRaises(ProxyPoolUnavailableError):
                pool.acquire_lease()
            pool.release_lease(first)
            self.assertEqual(pool.acquire_lease().url, first.url)


if __name__ == "__main__":
    unittest.main()
