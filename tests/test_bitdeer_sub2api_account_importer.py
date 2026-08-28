from __future__ import annotations

import unittest
from unittest.mock import patch

from apps.bitdeer.services.sub2api_account_importer import (
    Sub2ApiAccountImportError,
    Sub2ApiAccountImporter,
)


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class FakeSession:
    """记录请求的伪 Session，按 preset 顺序返回响应。"""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def request(self, method, url, *, headers=None, json=None, params=None, timeout=None, **kw):
        self.requests.append(
            {"method": method, "url": url, "headers": headers or {},
             "json": json, "params": params}
        )
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


MODELS = ["Qwen/Qwen3-VL-235B-A22B-Instruct", "deepseek-ai/DeepSeek-V3.2"]


class Sub2ApiAccountImporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.importer = Sub2ApiAccountImporter(
            base_url="https://sub2api.example",
            api_key="admin-test-key",
            group_name="bitdeer",
            timeout=5,
        )

    def _seq(self) -> list:
        # 按流程顺序的响应序列
        return [
            # 1. create account
            FakeResponse({"code": 0, "data": {"id": 12345}}),
            # 2. resolve group id (GET /admin/groups)
            FakeResponse({"code": 0, "data": {
                "items": [
                    {"id": 1, "name": "codex_free", "platform": "openai"},
                    {"id": 8, "name": "bitdeer", "platform": "openai"},
                ]
            }}),
            # 3. bind group (PUT group_ids)
            FakeResponse({"code": 0, "data": {"id": 12345}}),
            # 4. sync upstream models
            FakeResponse({"code": 0, "data": {"models": MODELS}}),
            # 5. write model_mapping (PUT)
            FakeResponse({"code": 0, "data": {"id": 12345}}),
            # 6. final GET account
            FakeResponse({"code": 0, "data": {
                "id": 12345,
                "credentials": {"model_mapping": {m: m for m in MODELS}},
                "extra": {"openai_responses_mode": "force_chat_completions"},
            }}),
        ]

    def _methods_in_order(self, fake: FakeSession) -> list:
        return [(r["method"], r["url"]) for r in fake.requests]

    def test_import_runs_four_steps_in_order(self) -> None:
        fake = FakeSession(self._seq())
        with patch.object(self.importer, "_session", fake):
            result = self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")
        self.assertEqual(result["id"], 12345)
        calls = self._methods_in_order(fake)
        # 期望请求顺序
        self.assertEqual(calls[0], ("POST", "https://sub2api.example/api/v1/admin/accounts"))
        self.assertEqual(calls[1], ("GET", "https://sub2api.example/api/v1/admin/groups"))
        self.assertEqual(calls[2], ("PUT", "https://sub2api.example/api/v1/admin/accounts/12345"))
        self.assertEqual(calls[3], ("POST",
            "https://sub2api.example/api/v1/admin/accounts/12345/models/sync-upstream"))
        self.assertEqual(calls[4], ("PUT", "https://sub2api.example/api/v1/admin/accounts/12345"))
        self.assertEqual(calls[5], ("GET", "https://sub2api.example/api/v1/admin/accounts/12345"))

    def test_create_body_has_required_fields(self) -> None:
        fake = FakeSession(self._seq())
        with patch.object(self.importer, "_session", fake):
            self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")
        # 第1次请求的 body
        body = fake.requests[0]["json"]
        self.assertEqual(body["name"], "bitdeer-test")
        self.assertEqual(body["platform"], "openai")
        self.assertEqual(body["type"], "apikey")
        self.assertEqual(body["concurrency"], 10)
        self.assertEqual(body["credentials"]["base_url"], "https://api-inference.bitdeer.ai/v1")
        self.assertEqual(body["credentials"]["api_key"], "bk-xxx")
        self.assertEqual(body["extra"]["openai_responses_mode"], "force_chat_completions")
        # 请求头携带 x-api-key
        self.assertEqual(fake.requests[0]["headers"]["x-api-key"], "admin-test-key")

    def test_concurrency_can_be_configured(self) -> None:
        importer = Sub2ApiAccountImporter(
            base_url="https://sub2api.example",
            api_key="admin-test-key",
            concurrency=4,
        )
        fake = FakeSession(self._seq())
        with patch.object(importer, "_session", fake):
            importer.import_account(name="bitdeer-test", api_key="bk-xxx")
        self.assertEqual(fake.requests[0]["json"]["concurrency"], 4)
        importer.close()

    def test_concurrency_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            Sub2ApiAccountImporter(
                base_url="https://sub2api.example",
                api_key="admin-test-key",
                concurrency=0,
            )

    def test_bind_group_uses_group_ids(self) -> None:
        fake = FakeSession(self._seq())
        with patch.object(self.importer, "_session", fake):
            self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")
        # 第3次（index=2）是绑组 PUT，body 用 group_ids=[8]
        bind_body = fake.requests[2]["json"]
        self.assertEqual(bind_body, {"group_ids": [8]})

    def test_write_model_mapping_carries_api_key(self) -> None:
        """写 model_mapping 时必须重传 api_key，否则密钥被清空。"""
        fake = FakeSession(self._seq())
        with patch.object(self.importer, "_session", fake):
            self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")
        # 第5次（index=4）是写映射 PUT
        write_body = fake.requests[4]["json"]
        creds = write_body["credentials"]
        self.assertEqual(creds["api_key"], "bk-xxx")
        self.assertEqual(creds["base_url"], "https://api-inference.bitdeer.ai/v1")
        # 每个上游模型映射到自身
        self.assertEqual(creds["model_mapping"], {m: m for m in MODELS})

    def test_empty_api_key_raises(self) -> None:
        with self.assertRaises(Sub2ApiAccountImportError):
            self.importer.import_account(name="x", api_key="")

    def test_empty_models_raises(self) -> None:
        seq = self._seq()
        # 替换 sync-upstream 响应（index=3）为空模型
        seq[3] = FakeResponse({"code": 0, "data": {"models": []}})
        fake = FakeSession(seq)
        with patch.object(self.importer, "_session", fake):
            with self.assertRaises(Sub2ApiAccountImportError):
                self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")

    def test_group_not_found_raises(self) -> None:
        seq = self._seq()
        # 替换 groups 响应（index=1）为不含 bitdeer
        seq[1] = FakeResponse({"code": 0, "data": {
            "items": [{"id": 1, "name": "codex_free", "platform": "openai"}]}})
        fake = FakeSession(seq)
        with patch.object(self.importer, "_session", fake):
            with self.assertRaises(Sub2ApiAccountImportError):
                self.importer.import_account(name="bitdeer-test", api_key="bk-xxx")

    def test_group_id_cached(self) -> None:
        """group_id 只解析一次：第二次 import 不再 GET /admin/groups。"""
        # 第二轮无需 GET /admin/groups 响应（group_id 已缓存），少一个响应
        second_round = self._seq()
        # 删掉第二轮的 groups 响应（index=1）
        del second_round[1]
        fake = FakeSession(self._seq() + second_round)
        with patch.object(self.importer, "_session", fake):
            self.importer.import_account(name="a", api_key="bk-1")
            self.importer.import_account(name="b", api_key="bk-2")
        # 第二轮不应再有 GET /admin/groups
        second_calls = fake.requests[6:]
        self.assertFalse(any(r["method"] == "GET" and r["url"].endswith("/admin/groups")
                             for r in second_calls))

    def test_close_closes_session(self) -> None:
        fake = FakeSession([])
        with patch.object(self.importer, "_session", fake):
            self.importer.close()
        self.assertTrue(getattr(fake, "closed", False))


if __name__ == "__main__":
    unittest.main()
