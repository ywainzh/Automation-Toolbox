"""微软邮箱服务验证码提供者（实现 VerificationCodeProvider）。

- ``fetch_accounts``：全量拉取微软邮箱账号（主邮箱 + 别名），供邮箱池收录；
- ``wait_for_code``：轮询 messages 接口直到提取到 ProxyScrape 验证码。

HTTP 通过 :class:`core.mail_http.MailHttpClient` 完成，构造时可注入，便于
测试不触网。
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from shared.core.mail_http import MailApiError, MailApiAuthError, MailHttpClient
from shared.models.mail import EmailAccount, MailMessage, MailMessagesResult
from shared.providers.base import VerificationCodeProvider
from shared.providers.email_verification.code_extract import extract_verification_code


class MicrosoftMailProvider(VerificationCodeProvider):
    """通过微软邮箱接口获取验证码。"""

    def __init__(
        self,
        *,
        http_client: MailHttpClient | None = None,
        poll_interval: float = 5.0,
        subject_filter: bool = True,
        code_extractor: Callable[[list[MailMessage]], str | None] = extract_verification_code,
        logger: logging.Logger | None = None,
    ) -> None:
        self.http_client = http_client
        self.poll_interval = float(poll_interval)
        if self.poll_interval <= 0:
            raise ValueError("邮箱轮询间隔必须大于 0 秒")
        self.subject_filter = bool(subject_filter)
        self._code_extractor = code_extractor
        self.logger = logger or logging.getLogger(__name__)

    def fetch_accounts(self) -> list[EmailAccount]:
        """全量拉取邮箱账号列表（主邮箱 + 别名），按地址去重。"""
        data = self.http_client.request_json(
            "GET", "/api/external/microsoft/accounts"
        )
        accounts: list[EmailAccount] = []
        seen: set[str] = set()
        for item in data.get("items", []) or []:
            account = str(item.get("account") or "").strip().lower()
            if not account or account in seen:
                continue
            seen.add(account)
            accounts.append(
                EmailAccount(
                    email=account,
                    row_type=str(item.get("rowType") or "primary"),
                    primary_account=str(
                        item.get("primaryAccount") or account
                    ).strip().lower(),
                    aliases=[
                        str(a).strip().lower()
                        for a in (item.get("aliases") or [])
                        if a
                    ],
                )
            )
        return accounts

    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        """轮询指定邮箱，直到提取到 ProxyScrape 验证码。"""
        if self.http_client is None:
            raise RuntimeError("邮箱服务 HTTP 客户端未配置")
        deadline = time.monotonic() + float(timeout)
        poll = 0
        while time.monotonic() < deadline:
            poll += 1
            result = self._fetch_messages(email)
            if result.messages:
                code = self._code_extractor(result.messages)
                if code:
                    self.logger.info(
                        "第 %d 次轮询命中验证码（%d 封邮件）",
                        poll,
                        len(result.messages),
                    )
                    return code
            self.logger.debug(
                "第 %d 次轮询未命中验证码（%d 封邮件），%.1fs 后重试",
                poll,
                len(result.messages),
                self.poll_interval,
            )
            time.sleep(self.poll_interval)

        raise TimeoutError(
            f"等待 {email} 收到 ProxyScrape 验证码超时（{float(timeout):.0f}s，"
            f"共轮询 {poll} 次）。邮件可能未到达，可调大 "
            "config.email_verification.timeout 后重试。"
        )

    def _fetch_messages(self, email: str) -> MailMessagesResult:
        data = self.http_client.request_json(
            "GET",
            "/api/external/microsoft/messages",
            params={"email": email, "mode": "auto"},
        )
        messages = [
            MailMessage(
                id=str(m.get("id") or ""),
                subject=str(m.get("subject") or ""),
                from_=str(m.get("from") or ""),
                preview=str(m.get("preview") or ""),
                content_type=str(m.get("contentType") or "text"),
                content=str(m.get("content") or ""),
                received_at=str(m.get("receivedAt") or ""),
                is_read=bool(m.get("isRead")),
            )
            for m in (data.get("messages") or [])
        ]
        return MailMessagesResult(
            account=str(data.get("account") or ""),
            requested_email=str(data.get("requestedEmail") or email),
            resolved_account=str(data.get("resolvedAccount") or ""),
            matched_alias=data.get("matchedAlias"),
            messages=messages,
        )


__all__ = ["MicrosoftMailProvider"]

