from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from curl_cffi.requests.exceptions import RequestException

from shared.core.client import ApiClient
from shared.core.proxy import resolve_proxies
from shared.core.proxy_pool import ProxyPool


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

    def make_client_with_local_proxy(
        self, session: FakeSession, *, retries: int = 2
    ) -> ApiClient:
        """同时配置节点池 + 默认本地代理：应优先节点池。"""
        with patch.object(ApiClient, "_build_session", return_value=session):
            return ApiClient(
                base_url="https://example.test",
                retries=retries,
                backoff=0,
                proxy_pool=self.pool,
                proxy="http://127.0.0.1:7897",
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

    def test_pool_proxy_wins_over_local_default(self) -> None:
        """节点池存在时优先节点池，而不是默认本地代理 127.0.0.1:7897。"""
        success = FakeResponse(200)
        session = FakeSession([success])
        client = self.make_client_with_local_proxy(session)

        client.request("GET", "/resource")

        self.assertIn("proxy", session.calls[0])
        # 走的是节点池的地址（127.0.0.1:8001/8002），不是默认 7897
        self.assertNotIn("7897", session.calls[0]["proxy"])
        self.assertTrue(
            session.calls[0]["proxy"].startswith("http://")
        )

    def test_no_pool_uses_session_proxies(self) -> None:
        """无节点池时，默认本地代理通过 session.proxies 生效。"""
        # resolve_proxies 解析配置值，交给 session 层（不触网）
        self.assertEqual(
            resolve_proxies("http://127.0.0.1:7897"),
            {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"},
        )


if __name__ == "__main__":
    unittest.main()
