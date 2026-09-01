from __future__ import annotations

import json
import unittest
from unittest import mock

from curl_cffi.requests.exceptions import RequestException

from apps.anyun.api.anyun import (
    AnyunApiError,
    AnyunClient,
    generate_device_uid,
    mask_token,
    parse_body,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, *, content: bytes | None = None):
        self.status_code = status_code
        self.content = content if content is not None else json.dumps(payload).encode("utf-8")


def _client(**kwargs) -> AnyunClient:
    with mock.patch("apps.anyun.api.anyun.requests.Session"):
        return AnyunClient(backoff=0, **kwargs)


class DeviceUidTests(unittest.TestCase):
    def test_is_32_hex_chars(self):
        uid = generate_device_uid()
        self.assertEqual(len(uid), 32)
        self.assertTrue(set(uid) <= set("0123456789abcdef"))

    def test_values_differ(self):
        self.assertNotEqual(generate_device_uid(), generate_device_uid())

    def test_explicit_uid_is_kept(self):
        self.assertEqual(_client(device_uid="a" * 32).device_uid, "a" * 32)


class MaskTokenTests(unittest.TestCase):
    def test_shows_prefix_and_length_only(self):
        masked = mask_token("0123456789abcdef" * 4)
        self.assertTrue(masked.startswith("01234567"))
        self.assertIn("len=64", masked)
        self.assertNotIn("89abcdef" * 3, masked)

    def test_empty_token(self):
        self.assertEqual(mask_token(""), "<empty>")


class ParseBodyTests(unittest.TestCase):
    def test_strips_nul_bytes(self):
        self.assertEqual(parse_body(b'{"code": 200}\x00\x00'), {"code": 200})

    def test_ignores_invalid_utf8(self):
        self.assertEqual(parse_body(b'{"code": \xff200}'), {"code": 200})

    def test_raises_on_garbage(self):
        with self.assertRaises(json.JSONDecodeError):
            parse_body(b"not json")


class UnwrapTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()

    def test_returns_data_on_success(self):
        response = _FakeResponse(200, {"code": 200, "data": {"token": "t"}})
        self.assertEqual(self.client._unwrap("/p", response), {"token": "t"})

    def test_business_code_not_200_raises(self):
        response = _FakeResponse(200, {"code": 401, "msg": "unauthorized"})
        with self.assertRaises(AnyunApiError) as ctx:
            self.client._unwrap("/p", response)
        self.assertIn("unauthorized", str(ctx.exception))

    def test_http_error_raises_even_when_code_is_200(self):
        response = _FakeResponse(403, {"code": 200, "data": {}})
        with self.assertRaises(AnyunApiError):
            self.client._unwrap("/p", response)

    def test_missing_data_returns_empty_dict(self):
        self.assertEqual(self.client._unwrap("/p", _FakeResponse(200, {"code": 200})), {})

    def test_non_json_body_raises_with_hex_preview(self):
        response = _FakeResponse(200, content=b"\x01\x02oops")
        with self.assertRaises(AnyunApiError) as ctx:
            self.client._unwrap("/p", response)
        self.assertIn("0102", str(ctx.exception))


class PostRetryTests(unittest.TestCase):
    def test_retries_retryable_status_then_succeeds(self):
        client = _client(retries=3)
        client._session.post.side_effect = [
            _FakeResponse(503),
            _FakeResponse(200, {"code": 200, "data": {"ok": True}}),
        ]
        self.assertEqual(client._post("/p", authed=False, json_body={}), {"ok": True})
        self.assertEqual(client._session.post.call_count, 2)

    def test_gives_up_after_retries(self):
        client = _client(retries=2)
        client._session.post.side_effect = RequestException("boom")
        with self.assertRaises(AnyunApiError):
            client._post("/p", authed=False, json_body={})
        self.assertEqual(client._session.post.call_count, 2)

    def test_non_retryable_status_fails_immediately(self):
        client = _client(retries=3)
        client._session.post.return_value = _FakeResponse(200, {"code": 500, "msg": "nope"})
        with self.assertRaises(AnyunApiError):
            client._post("/p", authed=False, json_body={})
        self.assertEqual(client._session.post.call_count, 1)

    def test_node_list_sends_empty_string_body(self):
        """上游对 {} 不认，body 必须是空串。"""
        client = _client()
        client.token = "tok"
        client._session.post.return_value = _FakeResponse(200, {"code": 200, "data": {"nodes": []}})
        client.node_list()
        self.assertEqual(client._session.post.call_args.kwargs["data"], "")
        self.assertNotIn("json", client._session.post.call_args.kwargs)


class HeaderTests(unittest.TestCase):
    def test_anonymous_headers_carry_no_token(self):
        headers = _client()._headers(authed=False)
        self.assertNotIn("X-Token", headers)
        self.assertIn("CFNetwork", headers["User-Agent"])

    def test_accept_encoding_excludes_brotli(self):
        self.assertNotIn("br", _client()._headers(authed=False)["Accept-Encoding"])

    def test_authed_headers_carry_token_and_platform(self):
        client = _client()
        client.token = "tok"
        headers = client._headers(authed=True)
        self.assertEqual(headers["X-Token"], "tok")
        self.assertEqual(headers["x-platform"], "ios")

    def test_no_browser_headers_leak_in(self):
        """不能混进 ApiClient 那套 Chrome/Windows 浏览器头。"""
        headers = _client()._headers(authed=True)
        for key in ("origin", "sec-ch-ua", "sec-fetch-site", "referer"):
            self.assertNotIn(key, {k.lower() for k in headers})


class EndpointTests(unittest.TestCase):
    def test_device_login_stores_token(self):
        client = _client(device_uid="b" * 32)
        client._session.post.return_value = _FakeResponse(200, {"code": 200, "data": {"token": "abc"}})
        self.assertEqual(client.device_login(), "abc")
        self.assertEqual(client.token, "abc")
        self.assertEqual(client._session.post.call_args.kwargs["json"]["deviceUid"], "b" * 32)

    def test_device_login_without_token_raises(self):
        client = _client()
        client._session.post.return_value = _FakeResponse(200, {"code": 200, "data": {}})
        with self.assertRaises(AnyunApiError):
            client.device_login()

    def test_node_list_requires_login(self):
        with self.assertRaises(AnyunApiError):
            _client().node_list()

    def test_connect_requires_login(self):
        with self.assertRaises(AnyunApiError):
            _client().connect(1)

    def test_node_list_drops_non_dict_entries(self):
        client = _client()
        client.token = "tok"
        client._session.post.return_value = _FakeResponse(
            200, {"code": 200, "data": {"nodes": [{"id": 1}, "junk", None]}}
        )
        self.assertEqual(client.node_list(), [{"id": 1}])

    def test_connect_returns_links(self):
        client = _client()
        client.token = "tok"
        client._session.post.return_value = _FakeResponse(
            200, {"code": 200, "data": {"links": ["vless://a", "", None]}}
        )
        self.assertEqual(client.connect(7), ["vless://a"])
        self.assertEqual(client._session.post.call_args.kwargs["json"], {"nodeId": 7})

    def test_connect_without_links_returns_empty(self):
        client = _client()
        client.token = "tok"
        client._session.post.return_value = _FakeResponse(200, {"code": 200, "data": {}})
        self.assertEqual(client.connect(1), [])


if __name__ == "__main__":
    unittest.main()
