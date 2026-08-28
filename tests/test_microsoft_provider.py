from __future__ import annotations

import time
import unittest

from apps.proxyscrape.core.mail_http import MailAccountNotFoundError, MailApiAuthError
from shared.providers.email_verification.microsoft import MicrosoftMailProvider


class FakeHttpClient:
    """不触网的假客户端：按调用顺序返回预设响应，记录请求。

    ``messages`` 可传「单轮邮件列表」或「多轮邮件列表的列表」——后者每次
    request_json 按顺序取下一轮（用于验证轮询多次后验证码到达）。
    """

    def __init__(self, *, accounts=None, messages=None, error=None):
        self._accounts = accounts or []
        self._messages_seq = None
        self._single_messages = None
        if isinstance(messages, list):
            # 列表元素全是 dict -> 单轮；否则视为多轮
            if messages and all(isinstance(m, dict) for m in messages):
                self._single_messages = messages
            else:
                self._messages_seq = list(messages)
        self._error = error
        self.calls: list[tuple] = []

    def request_json(self, method: str, path: str, *, params: dict | None = None) -> dict:
        self.calls.append((method, path, params))
        if self._error is not None:
            raise self._error
        if "accounts" in path:
            return {"items": self._accounts, "total": len(self._accounts)}
        if self._messages_seq is not None:
            messages = self._messages_seq.pop(0) if self._messages_seq else []
        else:
            messages = self._single_messages or []
        return {
            "account": "prim@outlook.com",
            "requestedEmail": (params or {}).get("email", ""),
            "resolvedAccount": "prim@outlook.com",
            "matchedAlias": None,
            "fetchedCount": len(messages),
            "messages": messages,
        }


def acc(email, row="primary", primary=None, aliases=None):
    return {
        "account": email,
        "rowType": row,
        "primaryAccount": primary or email,
        "aliases": aliases or [],
    }


def mail(subject, content, *, ctype="text", preview=""):
    return {
        "id": "x",
        "subject": subject,
        "from": "noreply@proxyscrape.com",
        "preview": preview,
        "contentType": ctype,
        "content": content,
        "receivedAt": "2026-08-09T00:00:00Z",
        "isRead": False,
    }


class FetchAccountsTests(unittest.TestCase):
    def test_parses_primary_and_alias(self):
        client = FakeHttpClient(
            accounts=[
                acc("A@outlook.com", "primary", aliases=["a+1@outlook.com"]),
                acc("a+1@outlook.com", "alias", primary="A@outlook.com"),
            ]
        )
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.1)
        accounts = provider.fetch_accounts()
        self.assertEqual(len(accounts), 2)
        # 主邮箱带 aliases
        prim = next(a for a in accounts if a.row_type == "primary")
        self.assertEqual(prim.aliases, ["a+1@outlook.com"])
        # 别名行 primary_account 指向主邮箱
        alias = next(a for a in accounts if a.row_type == "alias")
        self.assertEqual(alias.primary_account, "a@outlook.com")

    def test_deduplicates_case_insensitive(self):
        client = FakeHttpClient(
            accounts=[acc("A@outlook.com"), acc("a@outlook.com")]
        )
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.1)
        self.assertEqual(len(provider.fetch_accounts()), 1)


class WaitForCodeTests(unittest.TestCase):
    def test_uses_injected_code_extractor(self):
        client = FakeHttpClient(
            messages=[mail("Your verification code", "code: 577721")]
        )
        provider = MicrosoftMailProvider(
            http_client=client,
            poll_interval=0.1,
            code_extractor=lambda _messages: "577721",
        )
        self.assertEqual(
            provider.wait_for_code(email="a@outlook.com", timeout=5),
            "577721",
        )

    def test_first_poll_hits(self):
        client = FakeHttpClient(messages=[mail("Your verification code", "code: 1cf623a317")])
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.1)
        self.assertEqual(provider.wait_for_code(email="a@outlook.com", timeout=5), "1cf623a317")
        self.assertEqual(len(client.calls), 1)

    def test_polls_multiple_times_until_code_arrives(self):
        # 前两次空，第三次有码 -> 验证"多查几次"
        client = FakeHttpClient(
            messages=[
                [mail("Hello", "no code yet")],
                [mail("Hello", "still nothing")],
                [mail("Your verification code", "code: 1cf623a317")],
            ]
        )
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.05)
        self.assertEqual(provider.wait_for_code(email="a@outlook.com", timeout=5), "1cf623a317")
        self.assertGreaterEqual(len(client.calls), 3)

    def test_timeout_raises(self):
        client = FakeHttpClient(messages=[mail("Hello", "no code")])
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.01)
        with self.assertRaises(TimeoutError):
            provider.wait_for_code(email="a@outlook.com", timeout=0.2)

    def test_auth_error_propagates(self):
        client = FakeHttpClient(error=MailApiAuthError("bad key"))
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.1)
        with self.assertRaises(MailApiAuthError):
            provider.wait_for_code(email="a@outlook.com", timeout=1)

    def test_not_found_propagates(self):
        client = FakeHttpClient(error=MailAccountNotFoundError("gone"))
        provider = MicrosoftMailProvider(http_client=client, poll_interval=0.1)
        with self.assertRaises(MailAccountNotFoundError):
            provider.wait_for_code(email="gone@outlook.com", timeout=1)


if __name__ == "__main__":
    unittest.main()
