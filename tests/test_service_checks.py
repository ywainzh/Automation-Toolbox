from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

from apps.bitdeer.providers.captcha import icon_prompt
from web import service_checks


def _probe_answer_json() -> str:
    """样题的标准答案，格式与真实求解时模型该给的一致。"""
    return json.dumps([{"row": row, "answer": letter}
                       for row, letter in sorted(icon_prompt.PROBE_ANSWER.items())])


def _chat_reply(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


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

    def test_llm_check_solves_probe_image_with_real_captcha(self):
        session = _FakeSession(_FakeResponse(200, _chat_reply(_probe_answer_json())))
        values = {
            "apps.bitdeer.llm.api_base": "https://llm.example.test",
            "apps.bitdeer.llm.api_key": "secret-key",
            "apps.bitdeer.llm.model": "wanted-model",
        }
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm(values)

        self.assertTrue(result["ok"])
        self.assertEqual(result["level"], "ok")
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://llm.example.test/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["authorization"], "Bearer secret-key")
        self.assertNotIn("secret-key", result["message"])
        # 必须真的把一张验证码图发出去，而不是只探测 /v1/models
        content = kwargs["json"]["messages"][0]["content"]
        image = next(part for part in content if part["type"] == "image_url")
        self.assertTrue(image["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertGreater(len(image["image_url"]["url"]), 1000)
        self.assertEqual(kwargs["json"]["model"], "wanted-model")

    def test_llm_check_flags_model_that_answers_wrong(self):
        wrong = {row: letter for row, letter in icon_prompt.PROBE_ANSWER.items()}
        rows = sorted(wrong)
        wrong[rows[0]], wrong[rows[1]] = wrong[rows[1]], wrong[rows[0]]
        session = _FakeSession(_FakeResponse(200, _chat_reply(
            json.dumps([{"row": r, "answer": wrong[r]} for r in rows]))))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "model",
            })
        self.assertTrue(result["ok"])
        self.assertEqual(result["level"], "warn")
        self.assertIn("答错", result["message"])

    def test_llm_check_flags_model_that_cannot_read_images(self):
        session = _FakeSession(_FakeResponse(200, _chat_reply("抱歉，我无法查看图片。")))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "model",
            })
        self.assertFalse(result["ok"])
        self.assertEqual(result["level"], "warn")
        self.assertIn("识图", result["message"])

    def test_llm_check_surfaces_upstream_error_without_leaking_key(self):
        session = _FakeSession(_FakeResponse(404, {
            "error": {"message": "model not found for key secret-key"},
        }))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "model",
            })
        self.assertFalse(result["ok"])
        self.assertIn("404", result["message"])
        self.assertIn("model not found", result["message"])
        self.assertNotIn("secret-key", result["message"])

    def test_llm_check_does_not_duplicate_v1_path(self):
        session = _FakeSession(_FakeResponse(200, _chat_reply(_probe_answer_json())))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.check_llm({
                "apps.bitdeer.llm.api_base": "https://llm.example.test/v1/",
                "apps.bitdeer.llm.api_key": "secret-key",
                "apps.bitdeer.llm.model": "model",
            })
        self.assertTrue(result["ok"])
        self.assertEqual(session.calls[0][1], "https://llm.example.test/v1/chat/completions")

    def test_list_llm_models_returns_sorted_ids(self):
        session = _FakeSession(_FakeResponse(200, {"data": [{"id": "zeta"}, {"id": "Alpha"}]}))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.list_llm_models({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
            })
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["Alpha", "zeta"])
        method, url, kwargs = session.calls[0]
        self.assertEqual((method, url), ("GET", "https://llm.example.test/v1/models"))
        self.assertEqual(kwargs["headers"]["authorization"], "Bearer secret-key")

    def test_list_llm_models_reports_auth_failure(self):
        session = _FakeSession(_FakeResponse(401, {}))
        with patch.object(service_checks, "_new_session", return_value=session):
            result = service_checks.list_llm_models({
                "apps.bitdeer.llm.api_base": "https://llm.example.test",
                "apps.bitdeer.llm.api_key": "secret-key",
            })
        self.assertFalse(result["ok"])
        self.assertNotIn("secret-key", result["message"])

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
