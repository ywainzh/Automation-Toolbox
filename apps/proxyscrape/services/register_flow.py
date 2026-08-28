"""注册流程编排：把 api 端点 + 外部 provider 串成完整注册链路。

依赖全部通过构造注入，本模块不在内部 new 任何 provider/session，
便于测试与后续替换（人工验证方式、邮箱服务）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from apps.proxyscrape.api.account import AccountApi
from apps.proxyscrape.api.auth import AuthApi
from shared.core.client import ApiClient
from shared.models.account import AccountSummary, RegistrationResult
from shared.models.credential import ProxyCredential
from shared.models.overview import ServiceOverview
from shared.providers.base import TurnstileProvider, VerificationCodeProvider
from shared.utils.logger import get_logger


class FlowError(RuntimeError):
    """注册流程中某一步失败，携带步骤上下文。"""


@dataclass
class RegisteredAccount:
    """注册产物聚合——后续消费逻辑（落盘、接业务）直接消费此对象。"""

    registration: RegistrationResult
    overview: ServiceOverview
    proxies: list[ProxyCredential] = field(default_factory=list)
    accounts_summary: list[AccountSummary] = field(default_factory=list)

    @property
    def access_token(self) -> str:
        return self.registration.access_token

    @property
    def account_id(self) -> str:
        """注册赠送的第一个子账户 ID。"""
        subs = self.registration.user.subaccounts
        return subs[0].account_id if subs else ""

    def to_dict(self) -> dict:
        """序列化注册产物（供输出/落盘）。"""
        dc = self.overview.datacenter_shared
        return {
            "email": self.registration.user.email,
            "user_id": self.registration.user.id,
            "access_token": self.access_token,
            "account_id": self.account_id,
            "account_key": self.overview.key,
            "is_trial": self.overview.is_trial,
            "proxy_username": dc.proxy_username if dc else "",
            "proxy_password": dc.proxy_password if dc else "",
            "proxy_amount": dc.proxy_amount if dc else 0,
            "max_connections": self.overview.max_connections,
            "bandwidth": self.overview.bandwidth,
            "proxies": [p.to_dict() for p in self.proxies],
            "accounts_summary": [
                {
                    "id": a.id,
                    "type": a.type,
                    "label": a.label,
                    "status": a.status,
                    "days_remaining": a.days_remaining,
                    "expiry": a.expiry,
                    "proxy_amount": a.proxy_amount,
                }
                for a in self.accounts_summary
            ],
        }


class RegisterFlow:
    """ProxyScrape 注册全流程。

    数据流：
        人工验证 → register → (可选)重置验证码 → 取验证码 → verify-email
              → services/overview → getproxies 代理列表 → accounts-summary
    """

    def __init__(
        self,
        *,
        client: ApiClient,
        auth: AuthApi,
        account: AccountApi,
        turnstile: TurnstileProvider,
        code_provider: VerificationCodeProvider,
        reset_code_if_needed: bool = True,
        code_timeout: float = 120.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.client = client
        self.auth = auth
        self.account = account
        self.turnstile = turnstile
        self.code_provider = code_provider
        self.reset_code_if_needed = reset_code_if_needed
        self.code_timeout = float(code_timeout)
        if self.code_timeout <= 0:
            raise ValueError("验证码等待超时必须大于 0 秒")
        self.logger = logger or get_logger(self.__class__.__name__)

    def run(self, *, email: str, password: str) -> RegisteredAccount:
        """执行完整注册流程，返回聚合产物。任一步失败抛 FlowError。"""
        self.logger.info("===== 开始注册流程: %s =====", email)
        try:
            reg = self._do_register(email, password)
            self._do_verify(email, reg.access_token)
            return self._collect(reg)
        except FlowError:
            raise
        except Exception as e:
            raise FlowError(f"注册流程失败: {e}") from e
        finally:
            self.client.close()

    # ---- 步骤 ----

    def _do_register(self, email: str, password: str) -> RegistrationResult:
        self.logger.info("[1/4] 获取 Turnstile token")
        cf_token = self.turnstile.get_token(email=email, password=password)

        # 浏览器 provider 会公开本次使用的池内代理。注册请求复用同一出口，
        # 避免 Turnstile token 因浏览器/API 的 IP 不一致而被服务端拒绝。
        browser_proxy = getattr(self.turnstile, "current_proxy", None)
        if browser_proxy is not None:
            self.client.set_next_proxy(browser_proxy)

        self.logger.info("[2/4] 提交注册")
        reg = self.auth.register(
            email=email,
            password=password,
            cf_turnstile_token=cf_token,
        )
        # 后续请求自动带 Bearer
        self.client.set_token(reg.access_token)
        self.logger.info("      -> 用户 %s, 子账户 %s", reg.user.email, reg.user.subaccounts[0].account_id if reg.user.subaccounts else "无")
        return reg

    def _do_verify(self, email: str, token: str) -> None:
        if self.reset_code_if_needed:
            self.logger.info("[3/4] 触发重发验证码")
            self.auth.reset_verification_code(token=token)

        self.logger.info("[4/4] 等待邮箱验证码")
        code = self.code_provider.wait_for_code(
            email=email, timeout=self.code_timeout
        )

        self.logger.info("      验证邮箱 (code=%s)", code)
        self.auth.verify_email(token=token, verification_code=code)

    def _collect(self, reg: RegistrationResult) -> RegisteredAccount:
        account_id = reg.user.subaccounts[0].account_id if reg.user.subaccounts else ""
        if not account_id:
            raise FlowError("注册响应中没有子账户（无 Premium trial 赠送）")

        self.logger.info("      -> 拉取服务概览")
        overview = self.account.get_overview(account_id=account_id, token=reg.access_token)

        self.logger.info("      -> 拉取代理凭据")
        proxies = self.account.get_proxy_credentials(account_id=account_id, token=reg.access_token)

        self.logger.info("      -> 拉取账户摘要")
        summary = self.account.get_accounts_summary(token=reg.access_token)

        return RegisteredAccount(
            registration=reg,
            overview=overview,
            proxies=proxies,
            accounts_summary=summary,
        )
