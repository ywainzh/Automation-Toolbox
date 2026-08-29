from __future__ import annotations

import base64
import json
import unittest

from apps.grok.services.xai_oauth import (
    DEVICE_APPROVE_URL,
    DEVICE_CODE_URL,
    DEVICE_TOKEN_URL,
    DEVICE_VERIFY_URL,
    XaiOAuthError,
    decode_jwt_payload,
    poll_device_token,
    sso_to_token,
)


def jwt(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.sig"


SSO = jwt({"sub": "user-abc-123"})


class FakeResponse:
    def __init__(self, payload=None, *, status: int = 200, url: str = "", text: str = ""):
        self._payload = payload
        self.status_code = status
        self.url = url
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("非 JSON")
        return self._payload


class FakeSession:
    """按 URL 匹配预设响应；同一 URL 的多次调用依次消费队列。"""

    def __init__(self, routes: dict):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls: list[tuple[str, str, dict]] = []
        self.closed = False

    def _take(self, method: str, url: str, data=None):
        self.calls.append((method, url, dict(data or {})))
        queue = self.routes.get(url)
        if not queue:
            raise AssertionError(f"未预设响应: {method} {url}")
        return queue[0] if len(queue) == 1 else queue.pop(0)

    def get(self, url, **kw):
        return self._take("GET", url)

    def post(self, url, *, data=None, **kw):
        return self._take("POST", url, data)

    def close(self):
        self.closed = True


DEVICE_OK = FakeResponse(
    {
        "device_code": "dev-code-1",
        "user_code": "ABCD-1234",
        "interval": 1,
        "expires_in": 600,
        "verification_uri_complete": "https://accounts.x.ai/oauth2/device?user_code=ABCD-1234",
    }
)
TOKEN_OK = FakeResponse(
    {
        "access_token": jwt({"exp": 1800000000, "scope": "openid api:access"}),
        "refresh_token": "refresh-1",
        "id_token": jwt({"email": "a@b.com"}),
        "expires_in": 21600,
        "token_type": "Bearer",
    }
)


def routes(*, verify_url: str, approve=None, token=TOKEN_OK) -> dict:
    table = {
        "https://accounts.x.ai/": [FakeResponse(status=200, url="https://accounts.x.ai/home")],
        DEVICE_CODE_URL: [DEVICE_OK],
        "https://accounts.x.ai/oauth2/device?user_code=ABCD-1234": [FakeResponse(status=200)],
        DEVICE_VERIFY_URL: [FakeResponse(status=200, url=verify_url)],
        DEVICE_TOKEN_URL: [token],
    }
    if approve is not None:
        table[DEVICE_APPROVE_URL] = [approve]
    return table


class DecodeJwtTests(unittest.TestCase):
    def test_decodes_claims(self):
        self.assertEqual(decode_jwt_payload(jwt({"sub": "x"})), {"sub": "x"})

    def test_returns_empty_for_malformed(self):
        self.assertEqual(decode_jwt_payload("not-a-jwt"), {})
        self.assertEqual(decode_jwt_payload(""), {})


class SsoToTokenTests(unittest.TestCase):
    def _run(self, session) -> dict:
        import apps.grok.services.xai_oauth as mod

        original = mod.new_sso_session
        mod.new_sso_session = lambda sso, *, proxy="": session
        try:
            return sso_to_token(SSO)
        finally:
            mod.new_sso_session = original

    def test_verify_lands_on_done_skips_approve(self):
        session = FakeSession(routes(verify_url="https://auth.x.ai/oauth2/device/done"))
        token = self._run(session)
        self.assertEqual(token["refresh_token"], "refresh-1")
        self.assertNotIn(DEVICE_APPROVE_URL, [url for _, url, _ in session.calls])
        self.assertTrue(session.closed)

    def test_approve_is_posted_with_principal_id(self):
        session = FakeSession(
            routes(
                verify_url="https://auth.x.ai/oauth2/device/consent",
                approve=FakeResponse(status=200, url="https://auth.x.ai/oauth2/device/done"),
            )
        )
        self._run(session)
        approve = next(d for m, url, d in session.calls if url == DEVICE_APPROVE_URL)
        self.assertEqual(approve["action"], "allow")
        self.assertEqual(approve["principal_id"], "user-abc-123")
        self.assertEqual(approve["user_code"], "ABCD-1234")

    def test_approve_not_reaching_done_fails(self):
        session = FakeSession(
            routes(
                verify_url="https://auth.x.ai/oauth2/device/consent",
                # 200 但仍停在 consent 页：不能当成功，否则会一直 pending
                approve=FakeResponse(status=200, url="https://auth.x.ai/oauth2/device/consent"),
            )
        )
        with self.assertRaisesRegex(XaiOAuthError, "未到达 done"):
            self._run(session)

    def test_invalid_sso_redirected_to_signin(self):
        table = routes(verify_url="https://auth.x.ai/oauth2/device/done")
        table["https://accounts.x.ai/"] = [
            FakeResponse(status=200, url="https://accounts.x.ai/sign-in")
        ]
        with self.assertRaisesRegex(XaiOAuthError, "sso 无效"):
            self._run(FakeSession(table))

    def test_empty_sso_rejected(self):
        with self.assertRaisesRegex(XaiOAuthError, "sso 为空"):
            sso_to_token("")

    def test_device_code_missing_fields(self):
        table = routes(verify_url="https://auth.x.ai/oauth2/device/done")
        table[DEVICE_CODE_URL] = [FakeResponse({"user_code": "ABCD-1234"})]
        with self.assertRaisesRegex(XaiOAuthError, "缺少 device_code"):
            self._run(FakeSession(table))

    def test_verify_session_invalid(self):
        table = routes(verify_url="https://auth.x.ai/oauth2/device/consent")
        table[DEVICE_VERIFY_URL] = [FakeResponse(status=403, url="https://auth.x.ai/x")]
        with self.assertRaisesRegex(XaiOAuthError, "device/verify 会话无效"):
            self._run(FakeSession(table))


class PollDeviceTokenTests(unittest.TestCase):
    def _poll(self, responses, **kw):
        session = FakeSession({DEVICE_TOKEN_URL: responses})
        return poll_device_token(
            session, "dev-code-1", interval=1, logger=__import__("logging").getLogger("t"), **kw
        )

    def test_invalid_grant_within_grace_retries(self):
        token = self._poll(
            [FakeResponse({"error": "invalid_grant"}, status=400), TOKEN_OK],
            grace_seconds=30,
        )
        self.assertEqual(token["refresh_token"], "refresh-1")

    def test_invalid_grant_past_grace_is_terminal(self):
        with self.assertRaisesRegex(XaiOAuthError, "终态失败"):
            self._poll([FakeResponse({"error": "invalid_grant"}, status=400)], grace_seconds=0)

    def test_authorization_pending_then_success(self):
        token = self._poll([FakeResponse({"error": "authorization_pending"}, status=400), TOKEN_OK])
        self.assertTrue(token["access_token"])

    def test_access_denied_is_terminal(self):
        with self.assertRaisesRegex(XaiOAuthError, "access_denied"):
            self._poll([FakeResponse({"error": "access_denied"}, status=400)])

    def test_timeout_raises(self):
        with self.assertRaisesRegex(XaiOAuthError, "轮询超时"):
            self._poll([FakeResponse({"error": "authorization_pending"}, status=400)], poll_seconds=1)

    def test_defaults_filled_in(self):
        token = self._poll([FakeResponse({"access_token": "tok"})])
        self.assertEqual(token["token_type"], "Bearer")
        self.assertEqual(token["expires_in"], 21600)

    def test_empty_device_code_rejected(self):
        with self.assertRaisesRegex(XaiOAuthError, "device_code 为空"):
            poll_device_token(
                FakeSession({}), "", logger=__import__("logging").getLogger("t")
            )


if __name__ == "__main__":
    unittest.main()
