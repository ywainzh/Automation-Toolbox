from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from web import service_checks


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.proxies = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.closed = False

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.response

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.response

    def close(self):
        self.closed = True


class ServiceChecksTests(unittest.TestCase):
    def test_proxy_check_uses_submitted_proxy(self):
        session = _FakeSession(_FakeResponse(204, {}))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_proxy({"common.proxy": "127.0.0.1:7897"})

        self.assertTrue(result["ok"])
        self.assertEqual(session.proxies["http"], "http://127.0.0.1:7897")
        self.assertEqual(session.proxies["https"], "http://127.0.0.1:7897")
        self.assertEqual(session.calls[0][0], "GET")
        self.assertTrue(session.closed)

    def test_llm_check_authenticates_and_verifies_model(self):
        session = _FakeSession(_FakeResponse(200, {"data": [{"id": "wanted-model"}]}))
        values = {
            "apps.bitdeer.llm.api_base": "https://llm.example.test",
            "apps.bitdeer.llm.api_key": "secret-key",
            "apps.bitdeer.llm.model": "wanted-model",
        }
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm(values)

        self.assertTrue(result["ok"])
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://llm.example.test/v1/models")
        self.assertEqual(kwargs["headers"]["authorization"], "Bearer secret-key")
        self.assertNotIn("secret-key", result["message"])

    def test_llm_check_reports_missing_model(self):
        session = _FakeSession(_FakeResponse(200, {"data": [{"id": "other-model"}]}))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "wanted-model",
            })
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["message"])

    def test_llm_check_does_not_duplicate_v1_path(self):
        session = _FakeSession(_FakeResponse(200, {"data": [{"id": "model"}]}))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test/v1/",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "model",
            })
        self.assertTrue(result["ok"])
        self.assertEqual(session.calls[0][1], "https://llm.example.test/v1/models")

    def test_email_check_only_logs_in_and_does_not_echo_password(self):
        session = _FakeSession(_FakeResponse(200, {"code": 0, "data": {"token": "token-value"}}))
        values = {
            "common.email_verification.cloud_mail.api_base_url": "https://mail.example.test",
            "common.email_verification.cloud_mail.admin_email": "admin@example.test",
            "common.email_verification.cloud_mail.admin_password": "secret-password",
        }
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_email(values)

        self.assertTrue(result["ok"])
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://mail.example.test/api/login")
        self.assertEqual(kwargs["json"]["email"], "admin@example.test")
        self.assertEqual(kwargs["json"]["password"], "secret-password")
        self.assertNotIn("secret-password", result["message"])

    def test_unknown_check_type_is_rejected(self):
        with self.assertRaisesRegex(service_checks.CheckInputError, "不支持"):
            asyncio.run(service_checks.check_service("unknown", {}))


if __name__ == "__main__":
    unittest.main()
