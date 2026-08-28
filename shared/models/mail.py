"""微软邮箱服务的数据结构。

对应 ``microsoft-mail-api-doc.html`` 中 accounts / messages 两个接口的
最小字段集，只保留注册与取码需要的部分。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class EmailAccount:
    """一条可直接用于注册的邮箱地址（主邮箱或别名）。"""

    email: str                    # 完整地址（主邮箱或别名）
    row_type: str                 # "primary" | "alias"
    primary_account: str          # 所属主邮箱
    aliases: list[str] = field(default_factory=list)   # 主邮箱的别名列表

    def to_dict(self) -> dict:
        return {
            "email": self.email,
            "row_type": self.row_type,
            "primary_account": self.primary_account,
            "aliases": list(self.aliases),
        }


@dataclass
class MailMessage:
    """一封邮件（足够提取验证码的字段）。"""

    id: str
    subject: str
    from_: str
    preview: str
    content_type: str             # "html" | "text"
    content: str
    received_at: str
    is_read: bool


@dataclass
class MailMessagesResult:
    """messages 接口响应解析后的结果。"""

    account: str                  # 实际取信的主邮箱
    requested_email: str          # 调用方传入的邮箱（主或别名）
    resolved_account: str         # 实际用于取信的主邮箱
    matched_alias: str | None     # 请求的是别名时返回该别名
    messages: list[MailMessage] = field(default_factory=list)
