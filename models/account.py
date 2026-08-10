"""账户相关数据结构：注册结果、用户对象、子账户、账户摘要。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SubAccount:
    """用户下挂的子账户（注册即赠送 Premium trial）。"""

    account_id: str
    account_type: str
    label: str


@dataclass
class Account:
    """当前用户对象（对应 /auth/me 响应体）。"""

    id: str
    email: str
    email_verified: bool
    subaccounts: list[SubAccount] = field(default_factory=list)
    created: int | None = None


@dataclass
class RegistrationResult:
    """注册接口返回：access_token + 用户对象。"""

    access_token: str
    token_type: str
    expires_in: int
    user: Account


@dataclass
class AccountSummary:
    """账户摘要（对应 /accounts-summary 的 data.accounts[]）。"""

    id: str
    type: str
    label: str
    status: str
    days_remaining: int
    expiry: int
    proxy_amount: int
    has_auth: bool
