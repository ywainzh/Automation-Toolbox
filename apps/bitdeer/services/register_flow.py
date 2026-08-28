"""Bitdeer 注册流程编排。

数据流：
    浏览器发码（含图标点选） → 等邮箱验证码 → API 注册（RSA 密码）
    → TGC 换 service ticket → 浏览器跳 www.bitdeer.ai 完成登录
    → 抓取会话 cookies → 调用 GenerateAPIKey 创建 API key
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from apps.bitdeer.api.bitdeer_www import BitdeerWwwApi
from apps.bitdeer.core.www_client import WwwApiClient

from apps.bitdeer.api.bitdeer import BitdeerAccountApi
from shared.providers.base import VerificationCodeProvider
from apps.bitdeer.providers.captcha.camoufox_sign_up import BitdeerSignUpBrowser
from shared.utils.logger import get_logger


class FlowError(RuntimeError):
    """注册流程中某一步失败，携带步骤上下文。"""


@dataclass
class RegisteredAccount:
    email: str
    password: str
    ticket: str
    api_key: str = ""
    key_id: str = ""

    def to_dict(self) -> dict:
        result = {
            "email": self.email,
            "password": self.password,
            "ticket": self.ticket,
        }
        if self.api_key:
            result["api_key"] = self.api_key
        if self.key_id:
            result["key_id"] = self.key_id
        return result


class RegisterFlow:
    def __init__(
        self,
        *,
        api: BitdeerAccountApi,
        browser: BitdeerSignUpBrowser,
        code_provider: VerificationCodeProvider,
        code_timeout: float = 30.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.api = api
        self.browser = browser
        self.code_provider = code_provider
        self.code_timeout = float(code_timeout)
        if self.code_timeout <= 0:
            raise ValueError("验证码等待超时必须大于 0 秒")
        self.logger = logger or get_logger(self.__class__.__name__)

    def run(
        self,
        *,
        email: str,
        password: str,
        on_registered: "callable | None" = None,
    ) -> RegisteredAccount:
        """执行完整注册流程，返回注册产物；任一步失败抛 FlowError。

        :param on_registered: 注册接口成功拿到 TGC 后立即调用的回调（如标记邮箱
            used）。注册接口已成功即代表邮箱被消费，后续创建 key 失败时邮箱也
            不能再用来注册（否则服务端返回 email existed）。
        """
        self.logger.info("===== 开始注册流程: %s =====", email)
        try:
            with self.browser:
                self.logger.info("[1/5] 浏览器发送验证码（含图标点选）")
                self.browser.send_code(email=email)

                self.logger.info("[2/5] 等待邮箱验证码（上限 %.0fs）", self.code_timeout)
                code_started_at = time.monotonic()
                try:
                    code = self.code_provider.wait_for_code(
                        email=email, timeout=self.code_timeout
                    )
                except TimeoutError as exc:
                    elapsed = time.monotonic() - code_started_at
                    raise FlowError(f"接码超时（耗时 {elapsed:.1f}s）") from exc
                self.logger.info(
                    "      已收到验证码（耗时 %.1fs）",
                    time.monotonic() - code_started_at,
                )

                self.logger.info("[3/5] 提交注册")
                result = self.api.register(
                    email=email, password_plain=password, captcha_code=code
                )
                tgc = result["ticket"]
                self.logger.info("      注册成功，已取得 TGC")
                # 注册接口成功即消费邮箱：立即通知上层标记 used，
                # 避免后续步骤失败后邮箱被重试（会 2513 email existed）。
                if on_registered is not None:
                    try:
                        on_registered(email=email, password=password)
                    except Exception as exc:
                        self.logger.warning("on_registered 回调失败: %s", exc)

                self.logger.info("[4/5] 用 TGC 换取 service ticket")
                service_ticket = self.api.get_service_ticket(tgc)
                self.logger.info("      已取得 service ticket")

                self.logger.info("[5/5] 浏览器跳转 www.bitdeer.ai 完成登录")
                final_cookies = self.browser.complete_login(
                    service_ticket=service_ticket, timeout=60.0
                )
                self.logger.info("      登录跳转已完成")

                # 原此处有"按回车继续"调试暂停，已移除：headed 模式也应全自动。
                self.logger.info("使用 session cookies 创建 API 密钥...")
                api_key_result = self._create_api_key(
                    email=email, cookies=final_cookies
                )
                account = RegisteredAccount(
                    email=email,
                    password=password,
                    ticket=tgc,
                    api_key=api_key_result["api_key"],
                    key_id=api_key_result.get("key_id", ""),
                )
                self.logger.info(
                    "注册成功: %s（已创建 API key）",
                    email,
                )
                return account
        except FlowError:
            raise
        except Exception as e:
            raise FlowError(f"注册流程失败: {e}") from e

    def _create_api_key(self, *, email: str, cookies: list[dict]) -> dict:
        """用登录后的会话 cookies 调 www 接口生成 API key。"""
        with WwwApiClient(
            base_url="https://www.bitdeer.ai",
            timeout=30.0,
            retries=3,
            cookies=cookies,
            logger=self.logger,
        ) as www_client:
            www_api = BitdeerWwwApi(www_client, locale="zh", logger=self.logger)
            # 先校验会话是否有效（顺带确认登录态）
            keys = www_api.list_api_keys()
            self.logger.info("当前账号已有 %d 个 API key（掩码）", len(keys))
            name = f"auto-{email.split('@')[0]}"
            result = www_api.generate_api_key(name=name)
            self.logger.info("API key 创建成功")
            return result


__all__ = ["FlowError", "RegisteredAccount", "RegisterFlow"]
