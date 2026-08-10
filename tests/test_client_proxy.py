from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from curl_cffi.requests.exceptions import RequestException

from core.client import ApiClient
from core.proxy_pool import ProxyPool


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.calls: list[dict] = []
        self.closed = False

    def request(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed = True


class ApiClientProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        proxy_file = Path(self.temp_dir.name) / "proxies.txt"
        proxy_file.write_text(
            "http://u:p@127.0.0.1:8001\nhttp://u:p@127.0.0.1:8002\n",
            encoding="utf-8",
        )
        self.pool = ProxyPool(
            proxy_file,
            created_at="2026-08-09T00:00:00Z",
            now=lambda: datetime(2026, 8, 9, 1, tzinfo=timezone.utc),
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def make_client(self, session: FakeSession, *, retries: int = 2) -> ApiClient:
        with patch.object(ApiClient, "_build_session", return_value=session):
            return ApiClient(
                base_url="https://example.test",
                retries=retries,
                backoff=0,
                proxy_pool=self.pool,
            )

    def test_every_attempt_has_a_proxy_and_retry_rotates(self) -> None:
        success = FakeResponse(200)
        session = FakeSession([RequestException("network down"), success])
        client = self.make_client(session)

        response = client.request("GET", "/resource")

        self.assertIs(response, success)
        self.assertEqual(len(session.calls), 2)
        self.assertIn("proxy", session.calls[0])
        self.assertIn("proxy", session.calls[1])
        self.assertNotEqual(
            session.calls[0]["proxy"], session.calls[1]["proxy"]
        )

    def test_retryable_http_status_rotates_proxy(self) -> None:
        busy = FakeResponse(503)
        success = FakeResponse(200)
        session = FakeSession([busy, success])
        client = self.make_client(session)

        response = client.request("GET", "/resource")

        self.assertIs(response, success)
        self.assertTrue(busy.closed)
        self.assertNotEqual(
            session.calls[0]["proxy"], session.calls[1]["proxy"]
        )

    def test_next_request_can_reuse_browser_proxy_once(self) -> None:
        browser_proxy = self.pool.acquire()
        session = FakeSession([FakeResponse(200), FakeResponse(200)])
        client = self.make_client(session)
        client.set_next_proxy(browser_proxy)

        client.request("POST", "/register")
        client.request("GET", "/next")

        self.assertEqual(session.calls[0]["proxy"], browser_proxy.url)
        self.assertNotEqual(session.calls[1]["proxy"], browser_proxy.url)


if __name__ == "__main__":
    unittest.main()
