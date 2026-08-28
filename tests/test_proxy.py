from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from shared.core.proxy import apply_proxies, proxy_server_url, resolve_proxies


class ResolveProxiesTests(unittest.TestCase):
    @staticmethod
    def _clear_proxy_env():
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.pop(key, None)

    def test_explicit_value_wins_over_env(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9999"
            self.assertEqual(
                resolve_proxies("http://127.0.0.1:7897"),
                {
                    "http": "http://127.0.0.1:7897",
                    "https": "http://127.0.0.1:7897",
                },
            )

    def test_missing_scheme_prefixed(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            self.assertEqual(
                resolve_proxies("127.0.0.1:7897"),
                {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"},
            )

    def test_empty_falls_back_to_env(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:3128"
            self.assertEqual(
                resolve_proxies(""),
                {"http": "http://127.0.0.1:3128", "https": "http://127.0.0.1:3128"},
            )

    def test_empty_and_no_env_returns_none(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            self.assertIsNone(resolve_proxies(""))


class ApplyProxiesTests(unittest.TestCase):
    def test_sets_only_when_provided(self) -> None:
        class FakeSession:
            proxies = {}

        s = FakeSession()
        apply_proxies(s, {"http": "http://127.0.0.1:7897"})
        self.assertEqual(
            s.proxies,
            {"http": "http://127.0.0.1:7897"},
        )

        apply_proxies(s, None)
        self.assertEqual(
            s.proxies,
            {"http": "http://127.0.0.1:7897"},
        )  # None 不覆盖


class ProxyServerUrlTests(unittest.TestCase):
    def _clear_proxy_env(self):
        """清空所有大小写变体的代理环境变量（Windows 环境变量大小写不敏感）。"""
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            os.environ.pop(key, None)

    def test_explicit(self) -> None:
        self.assertEqual(
            proxy_server_url("http://127.0.0.1:7897"),
            "http://127.0.0.1:7897",
        )

    def test_missing_scheme_prefixed(self) -> None:
        self.assertEqual(proxy_server_url("127.0.0.1:7897"), "http://127.0.0.1:7897")

    def test_falls_back_to_env(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:3128"
            self.assertEqual(proxy_server_url(""), "http://127.0.0.1:3128")

    def test_empty_and_no_env_returns_empty(self) -> None:
        with patch.dict(os.environ, {}):
            self._clear_proxy_env()
            self.assertEqual(proxy_server_url(""), "")


if __name__ == "__main__":
    unittest.main()