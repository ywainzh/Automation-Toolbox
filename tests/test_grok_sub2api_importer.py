from __future__ import annotations

import base64
import json
import unittest

from apps.grok.services.sub2api_importer import (
    SUB2API_MODEL_MAPPING,
    Sub2ApiGrokImportError,
    Sub2ApiGrokImporter,
    build_account_container,
    build_credentials,
)


def jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.sig"


TOKEN = {
    "access_token": jwt({"exp": 1800000000, "scope": "openid api:access", "client_id": "cid-1"}),
    "refresh_token": "refresh-1",
    "id_token": jwt({"email": "claimed@x.com"}),
    "expires_in": 21600,
    "token_type": "Bearer",
}


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses: list):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.closed = False

    def request(self, method, url, *, headers=None, json=None, params=None, timeout=None, **kw):
        self.requests.append(
            {"method": method, "url": url, "headers": headers or {}, "json": json, "params": params}
        )
        return self.responses.pop(0)

    def close(self):
        self.closed = True


class BuildCredentialsTests(unittest.TestCase):
    def test_maps_token_fields(self):
        creds = build_credentials(TOKEN, email="a@b.com")
        self.assertEqual(creds["access_token"], TOKEN["access_token"])
        self.assertEqual(creds["refresh_token"], "refresh-1")
        self.assertEqual(creds["id_token"], TOKEN["id_token"])
        self.assertEqual(creds["base_url"], "https://cli-chat-proxy.grok.com/v1")
        self.assertEqual(creds["client_id"], "cid-1")
        self.assertEqual(creds["email"], "a@b.com")
        self.assertEqual(creds["token_type"], "Bearer")
        self.assertEqual(creds["scope"], "openid api:access")

    def test_expires_at_from_access_token_exp(self):
        self.assertEqual(build_credentials(TOKEN)["expires_at"], 1800000000)

    def test_email_falls_back_to_id_token_claim(self):
        self.assertEqual(build_credentials(TOKEN)["email"], "claimed@x.com")

    def test_model_mapping_is_a_copy(self):
        creds = build_credentials(TOKEN)
        self.assertEqual(creds["model_mapping"], SUB2API_MODEL_MAPPING)
        creds["model_mapping"]["grok"] = "tampered"
        self.assertEqual(SUB2API_MODEL_MAPPING["grok"], "grok")

    def test_missing_access_token_rejected(self):
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "缺少 access_token"):
            build_credentials({"refresh_token": "r"})


class BuildContainerTests(unittest.TestCase):
    def test_container_shape(self):
        container = build_account_container(TOKEN, name="a@b.com", email="a@b.com", concurrency=10)
        self.assertEqual(container["type"], "sub2api-data")
        self.assertEqual(container["version"], 1)
        self.assertEqual(container["proxies"], [])
        account = container["accounts"][0]
        self.assertEqual(account["name"], "a@b.com")
        self.assertEqual(account["platform"], "grok")
        self.assertEqual(account["type"], "oauth")
        self.assertEqual(account["concurrency"], 10)
        self.assertEqual(account["priority"], 1)
        self.assertEqual(account["rate_multiplier"], 1)
        self.assertTrue(account["auto_pause_on_expired"])
        self.assertEqual(account["extra"]["email"], "a@b.com")
        self.assertEqual(account["extra"]["import_source"], "cpa_json_xai")

    def test_empty_name_rejected(self):
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "账号名为空"):
            build_account_container(TOKEN, name="  ")


def ok(data):
    return FakeResponse({"code": 0, "data": data})


class ImporterTests(unittest.TestCase):
    def setUp(self):
        self.importer = Sub2ApiGrokImporter(
            base_url="https://sub2api.example",
            api_key="admin-test-key",
            group_name="Grok",
            concurrency=10,
            timeout=5,
        )

    def _install(self, responses):
        session = FakeSession(responses)
        self.importer._session = session
        return session

    def _happy_path(self):
        return [
            ok({"account_created": 1, "account_failed": 0}),          # 1. 导入数据
            ok({"items": [{"id": 77, "name": "a@b.com"}]}),           # 2. 反查 id
            ok([{"id": 7, "name": "Grok", "platform": "grok"}]),      # 3a. 分组
            ok({"has_risk": False}),                                  # 3b. 混合渠道检查
            ok({"updated": 1}),                                       # 3c. bulk-update
            ok({"id": 77, "platform": "grok", "type": "oauth",        # 4. 核对
                "concurrency": 10, "group_ids": [7],
                "credentials": {"model_mapping": SUB2API_MODEL_MAPPING}}),
        ]

    def test_full_import_flow(self):
        session = self._install(self._happy_path())
        final = self.importer.import_account(TOKEN, name="a@b.com", email="a@b.com")
        self.assertEqual(final["id"], 77)

        paths = [r["url"].replace("https://sub2api.example", "") for r in session.requests]
        self.assertEqual(
            paths,
            [
                "/api/v1/admin/accounts/data",
                "/api/v1/admin/accounts",
                "/api/v1/admin/groups/all",
                "/api/v1/admin/accounts/check-mixed-channel",
                "/api/v1/admin/accounts/bulk-update",
                "/api/v1/admin/accounts/77",
            ],
        )

    def test_import_body_uses_data_endpoint_conventions(self):
        session = self._install(self._happy_path())
        self.importer.import_account(TOKEN, name="a@b.com", email="a@b.com")
        body = session.requests[0]["json"]
        self.assertTrue(body["skip_default_group_bind"])
        self.assertEqual(body["data"]["accounts"][0]["platform"], "grok")
        self.assertTrue(session.requests[0]["headers"]["Idempotency-Key"].startswith("grok-"))

    def test_bulk_update_binds_resolved_group(self):
        session = self._install(self._happy_path())
        self.importer.import_account(TOKEN, name="a@b.com", email="a@b.com")
        self.assertEqual(
            session.requests[4]["json"],
            {"account_ids": [77], "group_ids": [7], "confirm_mixed_channel_risk": False},
        )

    def test_account_failed_raises(self):
        self._install([ok({"account_created": 0, "account_failed": 1, "errors": ["dup"]})])
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "account_failed=1"):
            self.importer.import_account(TOKEN, name="a@b.com")

    def test_name_must_match_exactly(self):
        # search 是模糊匹配，同前缀的其它账号不能被误认成本次导入的账号
        self._install([
            ok({"account_failed": 0}),
            ok({"items": [{"id": 9, "name": "a@b.com.bak"}]}),
        ])
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "未找到账号"):
            self.importer.import_account(TOKEN, name="a@b.com")

    def test_missing_group_raises(self):
        self._install([
            ok({"account_failed": 0}),
            ok({"items": [{"id": 77, "name": "a@b.com"}]}),
            ok([{"id": 3, "name": "other", "platform": "grok"}]),
        ])
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "未找到名为 'Grok'"):
            self.importer.import_account(TOKEN, name="a@b.com")

    def test_mixed_channel_risk_blocks_binding(self):
        self._install([
            ok({"account_failed": 0}),
            ok({"items": [{"id": 77, "name": "a@b.com"}]}),
            ok([{"id": 7, "name": "Grok", "platform": "grok"}]),
            ok({"has_risk": True}),
        ])
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "混合渠道风险"):
            self.importer.import_account(TOKEN, name="a@b.com")

    def test_http_error_raises(self):
        self._install([FakeResponse({"code": 401, "message": "unauthorized"}, status=401)])
        with self.assertRaisesRegex(Sub2ApiGrokImportError, "HTTP 401"):
            self.importer.import_account(TOKEN, name="a@b.com")

    def test_bad_config_rejected(self):
        with self.assertRaises(ValueError):
            Sub2ApiGrokImporter(base_url="not-a-url", api_key="k")
        with self.assertRaises(ValueError):
            Sub2ApiGrokImporter(base_url="https://x.example", api_key="")
        with self.assertRaises(ValueError):
            Sub2ApiGrokImporter(base_url="https://x.example", api_key="k", concurrency=0)


if __name__ == "__main__":
    unittest.main()
