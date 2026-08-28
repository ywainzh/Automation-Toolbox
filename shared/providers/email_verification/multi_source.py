"""多邮箱源验证码提供者：按邮箱归属路由到对应 provider。

微软邮箱在微软系统内取码（``GET /api/external/microsoft/messages``），
Cloud Mail 邮箱在 Cloud 系统内取码（``POST /api/public/emailList``），
两个接口互斥；且域名 ``0222999.xyz`` 两边都会出现，不能用域名唯一路由。

因此用邮箱池记录的 ``source`` 做首要路由依据：
- 池里有该邮箱 -> 按 ``pool.source_of(email)`` 路由；
- 池里没有但域名匹配 cloud 域名 -> 走 Cloud provider；
- 其余（默认）走微软 provider。

对 ``RegisterFlow._do_verify`` 零改动：仍是 ``wait_for_code(email, timeout)``。
"""

from __future__ import annotations

import logging

from shared.providers.base import VerificationCodeProvider

_SOURCE_MICROSOFT = "microsoft"
_SOURCE_CLOUD = "cloud_mail"


class MultiSourceCodeProvider(VerificationCodeProvider):
    """根据邮箱归属路由到微软或 Cloud Mail provider 的包装器。"""

    def __init__(
        self,
        *,
        microsoft: VerificationCodeProvider | None = None,
        cloud: VerificationCodeProvider | None = None,
        cloud_domains: set[str] | None = None,
        pool=None,
        logger: logging.Logger | None = None,
    ) -> None:
        """两个 provider 至少一个非空，否则所有邮箱都无法取码。"""
        if microsoft is None and cloud is None:
            raise ValueError("MultiSourceCodeProvider 需要至少一个 provider")
        self.microsoft = microsoft
        self.cloud = cloud
        self.cloud_domains = {d.strip().lower() for d in (cloud_domains or []) if d}
        self.pool = pool
        self.logger = logger or logging.getLogger(__name__)

    def _resolve(self, email: str) -> VerificationCodeProvider:
        """决定邮箱走哪个 provider。"""
        # 首要依据：邮箱池里记录的 source
        source = None
        if self.pool is not None:
            try:
                source = self.pool.source_of(email)
            except Exception:
                source = None
        if source == _SOURCE_CLOUD:
            if self.cloud is not None:
                return self.cloud
        elif source == _SOURCE_MICROSOFT:
            if self.microsoft is not None:
                return self.microsoft
        # 池里没有或用完：凭域名归属兜底
        domain = email.split("@")[-1].strip().lower() if "@" in email else ""
        if domain in self.cloud_domains and self.cloud is not None:
            return self.cloud
        if self.microsoft is not None:
            return self.microsoft
        return self.cloud  # 只剩 cloud

    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        provider = self._resolve(email)
        self.logger.debug(
            "邮箱 %s 交由 %s 取验证码",
            email,
            provider.__class__.__name__,
        )
        return provider.wait_for_code(email=email, timeout=timeout)


__all__ = ["MultiSourceCodeProvider"]