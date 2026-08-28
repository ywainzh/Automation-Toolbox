from __future__ import annotations

import unittest

from shared.providers.email_verification.cloud_mail import CloudMailProvider, _find_list


class FakeHttpClient:
    """不触网的假客户端：按调用顺序返回预设响应，记录请求。

    需要用回调记录分页参数，验证分页逻辑。
    """

    def __init__(self):
        self.calls = []
        self.services = []  # (method, path, params, json_body) 按序派发
        self._seq = []

    def set_pages(self, pages):
        """prepend 分页响应（每次 GET /api/user/list 消耗一条）。"""
        self._pages = list(pages)

    def set_messages_seq(self, msg_seq):
        self._msg_seq = list(msg_seq)

    def set_create_result(self, exc=None):
        self._create_exc = exc

    def request_json(self, method, path, *, params=None, json_body=None,
                     use_admin=False):
        self.calls.append((method, path, params, json_body, use_admin))
        if path.endswith("/api/user/list"):
            return self._pages.pop(0)
        if path.endswith("/api/public/emailList"):
            return self._msg_seq.pop(0)
        if path.endswith("/api/public/addUser"):
            if getattr(self, "_create_exc", None):
                raise self._create_exc
            return {"ok": True}
        raise AssertionError(f"未知路径: {path}")


def user(email):
    return {"userId": 1, "email": email, "status": 1, "isDel": 0}


def page(items, total=None, *, extra=None):
    return {"total": total if total is not None else len(items), "list": items, **(extra or {})}


def msg(subject, content=""):
    return {
        "id": "m1",
        "subject": subject,
        "from": "sender@proxyscrape.com",
        "receivedAt": "2026-08-15T00:00:00Z",
        "preview": content,
        "contentType": "text",
        "content": content,
        "isRead": False,
    }


class FetchAccountsTests(unittest.TestCase):
    def test_single_page(self):
        client = FakeHttpClient()
        client.set_pages([page([user("a@0222999.xyz"), user("b@zyspeed.xyz")], total=2)])
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        accounts = provider.fetch_accounts()
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0].row_type, "primary")
        self.assertEqual(accounts[0].primary_account, "a@0222999.xyz")
        # 只拉了一页
        self.assertEqual(
            len([c for c in client.calls if c[0] == "GET" and c[1].endswith("/api/user/list")]),
            1,
        )

    def test_multiple_pages_stops_at_total(self):
        client = FakeHttpClient()
        p1 = page([user(f"a{i}@0222999.xyz") for i in range(50)], total=120)
        p2 = page([user(f"b{i}@0222999.xyz") for i in range(50)], total=120)
        p3 = page([user(f"c{i}@0222999.xyz") for i in range(20)], total=120)
        client.set_pages([p1, p2, p3])
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        accounts = provider.fetch_accounts()
        self.assertEqual(len(accounts), 120)
        # 分页参数递增
        list_calls = [c for c in client.calls if c[1].endswith("/api/user/list")]
        nums = [c[2]["num"] for c in list_calls]
        self.assertEqual(nums, [1, 2, 3])
        sizes = [c[2]["size"] for c in list_calls]
        self.assertTrue(all(s == 50 for s in sizes))

    def test_total_from_count_field(self):
        client = FakeHttpClient()
        client.set_pages([{"count": 2, "list": [user("a@x.com"), user("b@x.com")]}])
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        self.assertEqual(len(provider.fetch_accounts()), 2)

    def test_deduplicates_case_insensitive(self):
        client = FakeHttpClient()
        client.set_pages([page([user("A@0222999.xyz"), user("a@0222999.xyz")], total=2)])
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        self.assertEqual(len(provider.fetch_accounts()), 1)


class WaitForCodeTests(unittest.TestCase):
    def test_uses_injected_code_extractor(self):
        client = FakeHttpClient()
        client.set_messages_seq([{"messages": [msg("Code", "code: 577721")]}])
        provider = CloudMailProvider(
            http_client=client,
            poll_interval=0.1,
            code_extractor=lambda _messages: "577721",
        )
        self.assertEqual(
            provider.wait_for_code(email="a@0222999.xyz", timeout=5),
            "577721",
        )

    def test_first_poll_hits(self):
        client = FakeHttpClient()
        client.set_messages_seq([
            {"messages": [msg("Your verification code", "code: 1cf623a317")]}
        ])
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        code = provider.wait_for_code(email="a@0222999.xyz", timeout=5)
        self.assertEqual(code, "1cf623a317")
        self.assertEqual(len(client.calls), 1)
        # emailList 请求体包含目标邮箱
        body = client.calls[0][3]
        self.assertEqual(body["toEmail"], "a@0222999.xyz")

    def test_polls_multiple_times_until_code_arrives(self):
        client = FakeHttpClient()
        client.set_messages_seq([
            {"messages": [msg("Hello", "nothing")]},
            {"messages": [msg("Hello", "still nothing")]},
            {"messages": [msg("Your code", "code: 1cf623a317")]},
        ])
        provider = CloudMailProvider(http_client=client, poll_interval=0.05)
        self.assertEqual(
            provider.wait_for_code(email="a@0222999.xyz", timeout=5),
            "1cf623a317",
        )
        self.assertGreaterEqual(len(client.calls), 3)

    def test_timeout_raises(self):
        client = FakeHttpClient()
        client.set_messages_seq([{"messages": [msg("Hello", "no code")]}] * 20)
        provider = CloudMailProvider(http_client=client, poll_interval=0.01)
        with self.assertRaises(TimeoutError):
            provider.wait_for_code(email="a@0222999.xyz", timeout=0.05)


class CreateAccountTests(unittest.TestCase):
    def test_create_account_returns_email_account(self):
        client = FakeHttpClient()
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        acc = provider.create_account("dylan123456", "0222999.xyz")
        self.assertEqual(acc.email, "dylan123456@0222999.xyz")
        self.assertEqual(acc.row_type, "primary")
        # 请求带 addUser body
        self.assertEqual(client.calls[0][1].endswith("/api/public/addUser"), True)
        self.assertEqual(
            client.calls[0][3], {"list": [{"email": "dylan123456@0222999.xyz"}]}
        )

    def test_create_account_missing_local_part_raises(self):
        client = FakeHttpClient()
        provider = CloudMailProvider(http_client=client, poll_interval=0.1)
        with self.assertRaises(ValueError):
            provider.create_account("", "0222999.xyz")


class FindListTests(unittest.TestCase):
    def test_find_list_variants(self):
        data = {"items": [{"a": 1}, {"a": 2}]}
        self.assertEqual(_find_list(data, ("list", "items", "records")), [{"a": 1}, {"a": 2}])

    def test_find_list_missing(self):
        self.assertEqual(_find_list({"nope": 1}, ("list", "items")), [])


if __name__ == "__main__":
    unittest.main()
