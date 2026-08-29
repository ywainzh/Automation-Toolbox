from __future__ import annotations

import unittest
from unittest.mock import patch

from shared.core.cloud_mail_http import (
    CloudMailAuthError,
    CloudMailHttpClient,
    _extract_business,
    _extract_token,
)


class FakeResponse:
    def __init__(self, *, status=200, json_data=None, text=""):
        self.status_code = status
        self._json = json_data
        self.text = text

    def json(self):
        return self._json


class FakeSession:
    """不触网的假 Session：按序返回预设响应，记录请求。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, *, method, url, params=None, json=None, headers=None,
                timeout=None):
        self.calls.append((method, url, params, json, headers))
        resp = self._responses.pop(0) if self._responses else FakeResponse()
        return resp

    def close(self):
        pass


def make_client(session=None):
    client = CloudMailHttpClient(
        base_url="http://yahooooo.cc.cd",
        admin_email="admin@yahooooo.cc.cd",
        admin_password="admin123",
        timeout=5,
        retries=1,
        backoff=0,
        impersonate="chrome146",
        login_cooldown=0,  # 测试不等待 token 生效
    )
    if session is not None:
        client._session = session
    return client


def login_resp(token="t1", *, path_hint="login"):
    # 登录响应：data 信封 + token
    return FakeResponse(json_data={"code": "200", "data": {"token": token}})


def biz_resp(data, *, code=None):
    payload = {"code": code if code is not None else "200"}
    payload.update(data)
    return FakeResponse(json_data=payload)


class ExtractTokenTests(unittest.TestCase):
    def test_top_level_token(self):
        self.assertEqual(_extract_token({"token": "x"}), "x")

    def test_compat_keys(self):
        for key in ("jwt", "accessToken", "authorization"):
            self.assertEqual(_extract_token({key: "x"}), "x")

    def test_nested_in_data(self):
        self.assertEqual(_extract_token({"data": {"jwt": "x"}}), "x")

    def test_none_when_missing(self):
        self.assertIsNone(_extract_token({"msg": "err"}))


class ExtractBusinessTests(unittest.TestCase):
    def test_unwrap_data(self):
        self.assertEqual(_extract_business({"data": {"a": 1}}), {"a": 1})

    def test_unwrap_first_matching_field(self):
        self.assertEqual(
            _extract_business({"data": {"a": 1}, "result": {"b": 2}}),
            {"a": 1},
        )

    def test_no_envelope_returns_self(self):
        self.assertEqual(_extract_business({"a": 1}), {"a": 1})

    def test_top_level_data_replaces(self):
        # 文档：data 可能是数组/列表
        self.assertEqual(_extract_business({"list": [1]}), {"list": [1]})


class TokenCacheTests(unittest.TestCase):
    def test_token_cached_after_first_login(self):
        session = FakeSession(
            [login_resp("t1"), biz_resp({"list": []}), biz_resp({"list": []})]
        )
        client = make_client(session)
        client.request_json("GET", "/api/user/list", use_admin=True)
        client.request_json("GET", "/api/user/list", use_admin=True)
        logins = [c for c in session.calls if c[0] == "POST" and "login" in c[1]]
        self.assertEqual(len(logins), 1)
        # 后续请求带缓存的 token（上游只认小写 authorization 头）
        headers = session.calls[1][4]
        self.assertEqual(headers["authorization"], "t1")
        self.assertNotIn("Authorization", headers)

    def test_public_and_admin_tokens_separate(self):
        session = FakeSession(
            [
                login_resp("t-admin", path_hint="login"),
                biz_resp({"list": [{"email": "a@x.com"}]}),
                login_resp("t-public", path_hint="genToken"),
                biz_resp({"messages": []}),
            ]
        )
        client = make_client(session)
        client.request_json("GET", "/api/user/list", use_admin=True)
        client.request_json("POST", "/api/public/emailList", use_admin=False)
        auth_header = session.calls[3][4]["authorization"]
        self.assertEqual(auth_header, "t-public")


class TokenRefreshTests(unittest.TestCase):
    def test_401_refreshes_and_retries(self):
        session = FakeSession(
            [
                login_resp("old"),
                FakeResponse(status=401, json_data={}),
                login_resp("new"),
                biz_resp({"list": []}),
            ]
        )
        client = make_client(session)
        data = client.request_json("GET", "/api/user/list", use_admin=True)
        self.assertEqual(data, {"list": []})
        # 401 后重新登录（出现 2 次 login）
        logins = [c for c in session.calls if c[0] == "POST" and "login" in c[1]]
        self.assertEqual(len(logins), 2)
        # 重试请求带着新 token
        headers = session.calls[3][4]
        self.assertEqual(headers["authorization"], "new")

    def test_401_after_refresh_raises_auth_error(self):
        session = FakeSession(
            [
                login_resp("old"),
                FakeResponse(status=401, json_data={}),
                login_resp("new"),
                FakeResponse(status=401, json_data={}),
            ]
        )
        client = make_client(session)
        with self.assertRaises(CloudMailAuthError):
            client.request_json("GET", "/api/user/list", use_admin=True)

    def test_business_401_refreshes_and_retries(self):
        """上游 HTTP 200 + 业务 code=401 也走刷新重试（token 未生效）。"""
        session = FakeSession(
            [
                login_resp("old"),
                FakeResponse(
                    json_data={
                        "code": 401,
                        "msg": "Authentication has expired. Please sign in again",
                    }
                ),
                login_resp("new"),
                biz_resp({"list": [{"email": "a@x.com"}]}),
            ]
        )
        client = make_client(session)
        data = client.request_json("GET", "/api/user/list", use_admin=True)
        self.assertEqual(data, {"list": [{"email": "a@x.com"}]})
        logins = [c for c in session.calls if c[0] == "POST" and "login" in c[1]]
        self.assertEqual(len(logins), 2)
        headers = session.calls[3][4]
        self.assertEqual(headers["authorization"], "new")

    def test_business_401_after_refresh_raises_auth_error(self):
        session = FakeSession(
            [
                login_resp("old"),
                FakeResponse(json_data={"code": 401, "msg": "expired"}),
                login_resp("new"),
                FakeResponse(json_data={"code": 401, "message": "still expired"}),
            ]
        )
        client = make_client(session)
        with self.assertRaises(CloudMailAuthError):
            client.request_json("GET", "/api/user/list", use_admin=True)


class ResponseParsingTests(unittest.TestCase):
    def test_code_empty_is_ok(self):
        session = FakeSession(
            [login_resp(), FakeResponse(json_data={"code": "", "list": []})]
        )
        client = make_client(session)
        self.assertEqual(
            client.request_json("GET", "/api/user/list", use_admin=True),
            {"list": []},
        )

    def test_code_zero_is_ok(self):
        session = FakeSession(
            [login_resp(), FakeResponse(json_data={"code": "0", "list": [1]})]
        )
        client = make_client(session)
        self.assertEqual(client.request_json("GET", "/api/user/list", use_admin=True), {"list": [1]})

    def test_business_failure_raises(self):
        session = FakeSession(
            [login_resp(), FakeResponse(json_data={"code": "500", "msg": "boom"})]
        )
        client = make_client(session)
        from shared.core.cloud_mail_http import CloudMailApiError

        with self.assertRaises(CloudMailApiError):
            client.request_json("GET", "/api/user/list", use_admin=True)


class ConstructionTests(unittest.TestCase):
    def test_missing_admin_credentials_raises(self):
        with self.assertRaises(ValueError):
            CloudMailHttpClient(
                base_url="http://x", admin_email="", admin_password=""
            )

    def test_valid_config_constructs(self):
        client = make_client()
        self.assertEqual(client.base_url, "http://yahooooo.cc.cd")

    def test_login_cooldown_applied_after_fresh_login(self):
        """新 token 登录后等待 login_cooldown 秒再发业务请求。"""
        session = FakeSession(
            [login_resp("t1"), biz_resp({"list": []})]
        )
        client = make_client(session)
        client.login_cooldown = 3.0
        with patch("shared.core.cloud_mail_http.time.sleep") as sleep_mock:
            client.request_json("GET", "/api/user/list", use_admin=True)
        # 登录后只 sleep 一次（冷却），业务请求不需要再次冷却
        self.assertEqual(sleep_mock.call_count, 1)

    def test_zero_cooldown_skips_sleep(self):
        session = FakeSession(
            [login_resp("t1"), biz_resp({"list": []})]
        )
        client = make_client(session)  # login_cooldown=0
        with patch("shared.core.cloud_mail_http.time.sleep") as sleep_mock:
            client.request_json("GET", "/api/user/list", use_admin=True)
        self.assertEqual(sleep_mock.call_count, 0)


if __name__ == "__main__":
    unittest.main()