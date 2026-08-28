from __future__ import annotations

import logging
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from apps.proxyscrape.providers.turnstile.browser import (
    ManualBrowserTurnstileProvider,
    TurnstilePageLoadError,
)
from apps.proxyscrape.providers.turnstile.mock import MockTurnstileProvider
from apps.proxyscrape.providers.turnstile.network import (
    NONESSENTIAL_URL_PATTERNS,
    TurnstileNetworkMonitor,
    apply_nonessential_blocking,
)


class FakeCdpSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict | None]] = []

    def send(self, method: str, params: dict | None = None) -> None:
        self.calls.append((method, params))


class FakeCdpContext:
    def __init__(self) -> None:
        self.session = FakeCdpSession()

    def new_cdp_session(self, page):
        return self.session


class FakeEventPage:
    def __init__(self) -> None:
        self.handlers = {}

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler


class FakeRequest:
    def __init__(self, url: str, failure: str = "") -> None:
        self.url = url
        self.failure = failure


class FakeFillLocator:
    def __init__(self) -> None:
        self.values: list[str] = []
        self.first = self

    def count(self) -> int:
        return 1

    def fill(self, value: str, *, timeout: int) -> None:
        self.values.append(value)


class FakePasswordLocators:
    def __init__(self) -> None:
        self.items = [FakeFillLocator(), FakeFillLocator()]

    def count(self) -> int:
        return len(self.items)

    def nth(self, index: int) -> FakeFillLocator:
        return self.items[index]


class FakeFormPage:
    def __init__(self) -> None:
        self.email = FakeFillLocator()
        self.passwords = FakePasswordLocators()

    def locator(self, selector: str):
        if selector == 'input[type="email"]':
            return self.email
        if selector == 'input[type="password"]':
            return self.passwords
        raise AssertionError(f"unexpected selector: {selector}")

    def is_closed(self) -> bool:
        return False


class FakeMissingLocator:
    first = None

    def __init__(self) -> None:
        self.first = self

    def count(self) -> int:
        return 0


class FakeMissingWidgetPage:
    def locator(self, selector: str) -> FakeMissingLocator:
        return FakeMissingLocator()

    def is_closed(self) -> bool:
        return False


class TurnstileBrowserTests(unittest.TestCase):
    def test_nonessential_blocking_keeps_turnstile_unblocked(self) -> None:
        self.assertFalse(
            any("challenges.cloudflare.com" in item for item in NONESSENTIAL_URL_PATTERNS)
        )
        context = FakeCdpContext()

        session = apply_nonessential_blocking(
            context,
            object(),
            logger=logging.getLogger("test"),
        )

        self.assertIs(session, context.session)
        self.assertEqual(context.session.calls[0][0], "Network.enable")
        self.assertEqual(context.session.calls[1][0], "Network.setBlockedURLs")

    def test_network_monitor_does_not_expose_query(self) -> None:
        page = FakeEventPage()
        monitor = TurnstileNetworkMonitor()
        monitor.attach(page)
        url = "https://challenges.cloudflare.com/turnstile/v0/api.js?secret=value"
        request = FakeRequest(url, "net::ERR_TUNNEL_CONNECTION_FAILED")

        page.handlers["request"](request)
        page.handlers["requestfailed"](request)
        summary = monitor.summary()

        self.assertIn("ERR_TUNNEL_CONNECTION_FAILED", summary)
        self.assertNotIn("secret", summary)
        self.assertNotIn("value", summary)

    def test_registration_fields_are_prefilled_without_terms(self) -> None:
        provider = ManualBrowserTurnstileProvider(block_nonessential=False)
        page = FakeFormPage()

        provider._fill_registration_form(
            page,
            email="jsoner522@0222999.xyz",
            password="RandomPassword1!",
            deadline=time.monotonic() + 1,
        )

        self.assertEqual(page.email.values, ["jsoner522@0222999.xyz"])
        self.assertEqual(page.passwords.items[0].values, ["RandomPassword1!"])
        self.assertEqual(page.passwords.items[1].values, ["RandomPassword1!"])

    def test_widget_wait_uses_full_configured_timeout(self) -> None:
        provider = ManualBrowserTurnstileProvider(
            timeout=120,
            block_nonessential=False,
        )

        with self.assertRaisesRegex(TurnstilePageLoadError, "120s"):
            provider._wait_for_widget(
                FakeMissingWidgetPage(),
                time.monotonic() - 0.01,
            )

    def test_mock_accepts_registration_context(self) -> None:
        provider = MockTurnstileProvider("manual-token")

        token = provider.get_token(email="user@example.com", password="Password1!")

        self.assertEqual(token, "manual-token")

    def test_browser_provider_is_single_concurrency_per_process(self) -> None:
        providers = [
            ManualBrowserTurnstileProvider(block_nonessential=False),
            ManualBrowserTurnstileProvider(block_nonessential=False),
        ]
        state_lock = threading.Lock()
        active = 0
        maximum = 0

        def fake_run(*, email: str = "", password: str = "") -> str:
            nonlocal active, maximum
            with state_lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with state_lock:
                active -= 1
            return "token"

        for provider in providers:
            provider._get_token_serial = fake_run

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(
                    lambda provider: provider.get_token(),
                    providers,
                )
            )

        self.assertEqual(results, ["token", "token"])
        self.assertEqual(maximum, 1)


if __name__ == "__main__":
    unittest.main()
