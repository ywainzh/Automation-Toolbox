"""外部依赖提供者：Turnstile 人工验证、邮箱验证码。

在对应子包实现新类即可替换具体提供方式，业务层（api / services）无需
改动。
"""

from providers.base import TurnstileProvider, VerificationCodeProvider

__all__ = ["TurnstileProvider", "VerificationCodeProvider"]
