"""HTTP 邮箱服务验证码提供者（占位桩）。

对接专门邮箱服务（能生成邮箱、查看验证码）时在此实现。业务层零改动，
只需在 config 把 ``email_verification.provider`` 改为 ``http`` 并填服务配置。
"""

from __future__ import annotations

from shared.providers.base import VerificationCodeProvider


class HTTPVerificationCodeProvider(VerificationCodeProvider):
    """通过邮箱服务 API 获取验证码。"""

    def __init__(self, *, url: str = "", api_key: str = "") -> None:
        self.url = url
        self.api_key = api_key

    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        raise NotImplementedError(
            "HTTP 邮箱服务尚未接入。请实现 HTTPVerificationCodeProvider."
            "wait_for_code()，或先用 MockVerificationCodeProvider 手动验证。"
        )
