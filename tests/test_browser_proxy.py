from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from shared.core.proxy_pool import ProxyPool
from apps.proxyscrape.providers.turnstile.browser import ManualBrowserTurnstileProvider


class FakeContext:
    def __init__(self) -> None:
        self.page = object()

    def new_page(self):
        return self.page

    def close(self) -> None:
        pass


class FakeBrowser:
    def __init__(self) -> None:
        self.context = FakeContext()
        self.context_options = None

    def new_context(self, **kwargs):
        self.context_options = kwargs
        return self.context

    def close(self) -> None:
        pass


class FakeChromium:
    def __init__(self) -> None:
        self.browser = FakeBrowser()
        self.launch_options = None

    def launch(self, **kwargs):
        self.launch_options = kwargs
        return self.browser


class FakePlaywright:
    def __init__(self) -> None:
        self.chromium = FakeChromium()

    def stop(self) -> None:
        pass


class BrowserProxyTests(unittest.TestCase):
    def test_chromium_launch_receives_pool_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            proxy_file = Path(temp_dir) / "proxies.txt"
            proxy_file.write_text(
                "http://browser-user:browser-pass@127.0.0.1:9000\n",
                encoding="utf-8",
            )
            pool = ProxyPool(
                proxy_file,
                created_at="2026-08-09T00:00:00Z",
                now=lambda: datetime(2026, 8, 9, 1, tzinfo=timezone.utc),
            )
            provider = ManualBrowserTurnstileProvider(proxy_pool=pool)
            fake_playwright = FakePlaywright()
            provider._start_playwright = lambda: fake_playwright

            page = provider._open_browser()

            self.assertIs(page, fake_playwright.chromium.browser.context.page)
            self.assertEqual(
                fake_playwright.chromium.launch_options["proxy"],
                {
                    "server": "http://127.0.0.1:9000",
                    "username": "browser-user",
                    "password": "browser-pass",
                },
            )
            self.assertFalse(
                any(
                    str(arg).startswith("--ruyi=")
                    for arg in fake_playwright.chromium.launch_options["args"]
                )
            )
            self.assertIsNotNone(provider.current_proxy)
            provider.close()


if __name__ == "__main__":
    unittest.main()
