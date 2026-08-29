"""Grok（xAI）注册流程编排。

数据流：
    打开 accounts.x.ai 注册页 → 填邮箱提交 → 等 Cloud Mail 收验证码
    → 填验证码提交 → 填姓名/密码并过 Turnstile → 等 sso cookie 落地

浏览器由 :class:`GrokSignUpBrowser` 提供并在 ``with`` 块内跨全部五步存活；
邮箱与验证码由本项目的 Cloud Mail 提供（:class:`VerificationCodeProvider`）。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from apps.grok.providers.signup_browser import GrokSignUpBrowser
from apps.grok.utils.profile import build_profile
from shared.providers.base import VerificationCodeProvider
from shared.utils.logger import get_logger


class FlowError(RuntimeError):
    """注册流程中某一步失败，携带步骤上下文。"""


@dataclass
class RegisteredAccount:
    email: str
    password: str
    sso: str
    given_name: str = ""
    family_name: str = ""
    # sso 换出的 OAuth token，注册流程本身不填，由 xai_oauth 换取后回写
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    expires_in: int = 0

    def to_dict(self) -> dict:
        result = {"email": self.email, "password": self.password, "sso": self.sso}
        if self.given_name or self.family_name:
            result["name"] = f"{self.given_name} {self.family_name}".strip()
        for key in ("access_token", "refresh_token", "id_token", "expires_in"):
            value = getattr(self, key)
            if value:
                result[key] = value
        return result

    def token_payload(self) -> dict:
        """回写的 token 字段还原成 OAuth token dict（供 sub2api 导入用）。"""
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "id_token": self.id_token,
            "expires_in": self.expires_in,
        }

    def to_line(self) -> str:
        """与参考项目一致的落盘行格式。"""
        return f"{self.email}----{self.password}----{self.sso}"


class RegisterFlow:
    def __init__(
        self,
        *,
        browser: GrokSignUpBrowser,
        code_provider: VerificationCodeProvider,
        code_timeout: float = 120.0,
        resend_after: float = 60.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.browser = browser
        self.code_provider = code_provider
        self.code_timeout = float(code_timeout)
        if self.code_timeout <= 0:
            raise ValueError("验证码等待超时必须大于 0 秒")
        self.resend_after = float(resend_after)
        self.logger = logger or get_logger(self.__class__.__name__)

    def run(
        self,
        *,
        email: str,
        password: str,
        on_registered: "callable | None" = None,
    ) -> RegisteredAccount:
        """执行完整注册流程，返回注册产物；任一步失败抛 FlowError。

        :param on_registered: 验证码提交成功后立即调用的回调（如标记邮箱 used）。
            验证码一旦被消费，该邮箱在 xAI 侧已建号，后续步骤失败也不能重用。
        """
        self.logger.info("===== 开始注册流程: %s =====", email)
        given_name, family_name = build_profile()
        try:
            with self.browser:
                self.logger.info("[1/5] 打开注册页")
                self.browser.open_signup_page()

                self.logger.info("[2/5] 填写邮箱并提交")
                self.browser.fill_email_and_submit(email)

                self.logger.info("[3/5] 等待邮箱验证码（上限 %.0fs）", self.code_timeout)
                code = self._wait_for_code(email)

                self.logger.info("[4/5] 填写验证码并提交")
                self.browser.fill_code_and_submit(code)
                if on_registered is not None:
                    try:
                        on_registered(email=email, password=password)
                    except Exception as exc:
                        self.logger.warning("on_registered 回调失败: %s", exc)

                self.logger.info("[5/5] 填写资料页并等待 sso cookie")
                self.browser.fill_profile_and_submit(
                    given_name=given_name,
                    family_name=family_name,
                    password=password,
                )
                sso = self.browser.wait_for_sso_cookie(email=email, password=password)

                self.logger.info("注册成功: %s", email)
                return RegisteredAccount(
                    email=email,
                    password=password,
                    sso=sso,
                    given_name=given_name,
                    family_name=family_name,
                )
        except FlowError:
            raise
        except Exception as exc:
            raise FlowError(f"注册流程失败: {exc}") from exc

    def _wait_for_code(self, email: str) -> str:
        """等验证码；久等不到就点一次「重新发送」再等剩余时间。

        xAI 偶发不发首封邮件，此时干等到超时会白白废掉一个邮箱。
        """
        started = time.monotonic()
        first_wait = self.code_timeout
        resend = 0 < self.resend_after < self.code_timeout
        if resend:
            first_wait = self.resend_after
        try:
            code = self.code_provider.wait_for_code(email=email, timeout=first_wait)
        except TimeoutError:
            if not resend:
                raise FlowError(f"接码超时（{self.code_timeout:.0f}s）") from None
            self.logger.info("      %.0fs 未收到验证码，点击重新发送", self.resend_after)
            self.browser.resend_code()
            remaining = self.code_timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise FlowError(f"接码超时（{self.code_timeout:.0f}s）") from None
            try:
                code = self.code_provider.wait_for_code(email=email, timeout=remaining)
            except TimeoutError as exc:
                elapsed = time.monotonic() - started
                raise FlowError(f"接码超时（耗时 {elapsed:.1f}s）") from exc
        self.logger.info(
            "      已收到验证码 %s（耗时 %.1fs）", code, time.monotonic() - started
        )
        return code


__all__ = ["FlowError", "RegisterFlow", "RegisteredAccount"]
