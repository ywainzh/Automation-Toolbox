"""Cloud Mail 邮箱服务验证码提供者（实现 VerificationCodeProvider）。

- ``fetch_accounts``：分页拉取 Cloud Mail 邮箱账号（每页 max 50 条，多查几页
  直到查完全部），供邮箱池收录；
- ``wait_for_code``：轮询 emailList 接口直到提取到 Bitdeer 验证码；
- ``create_account``：列表用尽后用 addUser 新建邮箱并插入池。

HTTP 通过 :class:`core.cloud_mail_http.CloudMailHttpClient` 完成，构造时可注入，
便于测试不触网。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from shared.core.cloud_mail_http import CloudMailApiError, CloudMailHttpClient
from shared.models.mail import EmailAccount, MailMessage
from shared.providers.base import VerificationCodeProvider
from shared.providers.email_verification.code_extract import extract_verification_code

_PAGE_SIZE = 50              # 上游实际每页最多返回 50 条（size 传更大也只回 50）
_LIST_STATUS = -1            # 全部状态
_LIST_IS_DEL = 0             # 未删除
# 部分 Cloud Mail 部署会直接把账号数组放在 ``data`` 字段，
# 另一部分则使用 list/items/records；统一兼容这些响应形态。
_ACCOUNT_KEYS = ("list", "items", "records", "users", "rows", "data")
_MESSAGE_KEYS = ("data", "messages", "list", "items", "records")


def _find_list(data: dict, keys: tuple[str, ...]) -> list[dict]:
    """在业务 dict 中按候选键名找邮箱/邮件数组。"""
    for key in keys:
        val = data.get(key)
        if isinstance(val, list):
            return [v for v in val if isinstance(v, dict)]
    return []


def _find_total(data: dict) -> int | None:
    """兼容读取总数：total / count / totalCount / itemTotal / pageTotal。"""
    for key in ("total", "count", "totalCount", "itemTotal", "pageTotal"):
        val = data.get(key)
        if isinstance(val, (int, float)):
            return int(val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return None


class CloudMailProvider(VerificationCodeProvider):
    """通过 Cloud Mail 上游接口获取验证码与邮箱清单。"""

    def __init__(
        self,
        *,
        http_client: CloudMailHttpClient | None = None,
        poll_interval: float = 5.0,
        logger: logging.Logger | None = None,
        task_label: str = "自动化任务",
        code_extractor: Callable[[list[MailMessage]], str | None] = extract_verification_code,
        monotonic=None,
        sleep=None,
    ) -> None:
        self.http_client = http_client
        self.poll_interval = float(poll_interval)
        if self.poll_interval <= 0:
            raise ValueError("邮箱轮询间隔必须大于 0 秒")
        self.logger = logger or logging.getLogger(__name__)
        self.task_label = str(task_label or "自动化任务")
        self._code_extractor = code_extractor
        self._monotonic = monotonic or time.monotonic
        self._sleep = sleep or time.sleep

    # ---- 拉取列表 ----

    def fetch_accounts(self) -> list[EmailAccount]:
        """分页拉取 Cloud Mail 全部邮箱账号，避免重复，返回 EmailAccount 列表。

        终止：本页为空，或累计原始条数（含重复）已到达 total，防止死循环。
        """
        if self.http_client is None:
            raise RuntimeError("Cloud Mail HTTP 客户端未配置")
        accounts: list[EmailAccount] = []
        seen: set[str] = set()
        num = 1
        fetched = 0  # 原始条数（含重复），用于对照上游 total
        while True:
            page = self.http_client.request_json(
                "GET",
                "/api/user/list",
                params={
                    "num": num,
                    "size": _PAGE_SIZE,
                    "status": _LIST_STATUS,
                    "isDel": _LIST_IS_DEL,
                    "email": "",
                },
                use_admin=True,
            )
            items = _find_list(page, _ACCOUNT_KEYS)
            total = _find_total(page)
            fetched += len(items)
            for item in items:
                email = str(item.get("email") or "").strip().lower()
                if not email or email in seen:
                    continue
                seen.add(email)
                accounts.append(
                    EmailAccount(
                        email=email,
                        row_type="primary",
                        primary_account=email,
                        aliases=[],
                    )
                )
            self.logger.debug(
                "Cloud Mail 已拉取第 %d 页(%d 条)，累计 %d（total=%s）",
                num, len(items), fetched, total,
            )
            # 终止条件：本页为空，或已拿满原始条数
            if not items:
                break
            if total is not None and fetched >= total:
                break
            num += 1
        self.logger.info("Cloud Mail 全量拉取完成：共 %d 个邮箱", len(accounts))
        return accounts

    # ---- 取验证码 ----

    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        """轮询指定邮箱，直到提取到当前任务验证码。"""
        if self.http_client is None:
            raise RuntimeError("Cloud Mail HTTP 客户端未配置")
        timeout = float(timeout)
        if timeout <= 0:
            raise ValueError("邮箱验证码等待超时必须大于 0 秒")
        started_at = self._monotonic()
        deadline = started_at + timeout
        poll = 0
        while self._monotonic() < deadline:
            poll += 1
            messages = self._fetch_messages(email)
            code = self._code_extractor(messages)
            if code:
                self.logger.info(
                    "第 %d 次轮询命中验证码（%d 封邮件）",
                    poll,
                    len(messages),
                )
                return code
            remaining = max(0.0, deadline - self._monotonic())
            sleep_for = min(self.poll_interval, remaining)
            self.logger.debug(
                "第 %d 次轮询未命中验证码（%d 封邮件），剩余 %.1fs，%.1fs 后重试",
                poll, len(messages), remaining, sleep_for,
            )
            if sleep_for > 0:
                self._sleep(sleep_for)

        raise TimeoutError(
            f"接码超时（{timeout:.0f}s，共轮询 {poll} 次，邮箱 {email}）。"
            f"实际等待 {self._monotonic() - started_at:.1f}s；"
            f"{self.task_label}验证码等待超时，请调大 config.email_verification.timeout 后重试。"
        )

    def _fetch_messages(self, email: str) -> list[MailMessage]:
        data = self.http_client.request_json(
            "POST",
            "/api/public/emailList",
            json_body={
                "toEmail": email,
                "type": 0,
                "isDel": 0,
                "timeSort": "desc",
                "num": 1,
                "size": 100,
            },
            use_admin=False,
        )
        raw_msgs = _find_list(data, _MESSAGE_KEYS)
        return [
            MailMessage(
                # 上游实际字段：emailId / sendEmail / createTime；
                # 同时兼容旧映射 id / from / receivedAt
                id=str(m.get("emailId") or m.get("id") or ""),
                subject=str(m.get("subject") or ""),
                from_=str(m.get("sendEmail") or m.get("from") or ""),
                preview=str(m.get("preview") or ""),
                content_type=str(m.get("contentType") or "text"),
                content=str(m.get("content") or ""),
                received_at=str(
                    m.get("createTime") or m.get("receivedAt") or ""
                ),
                is_read=bool(m.get("isRead")),
            )
            for m in raw_msgs
            if isinstance(m, dict)
        ]

    # ---- 新建邮箱 ----

    def create_account(self, local_part: str, domain: str) -> EmailAccount:
        """用 addUser 新建一个邮箱；成功返回 EmailAccount，失败抛异常。"""
        if self.http_client is None:
            raise RuntimeError("Cloud Mail HTTP 客户端未配置")
        if not local_part or not domain:
            raise ValueError("Cloud Mail 新建邮箱需要 local_part 与 domain")
        email = f"{local_part}@{domain}"
        self.http_client.request_json(
            "POST",
            "/api/public/addUser",
            json_body={"list": [{"email": email}]},
            use_admin=False,
        )
        self.logger.info("Cloud Mail 已新建邮箱: %s", email)
        return EmailAccount(
            email=email,
            row_type="primary",
            primary_account=email,
            aliases=[],
        )


__all__ = ["CloudMailProvider", "find_list", "find_total"]
