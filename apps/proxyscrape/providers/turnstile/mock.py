"""Mock Turnstile 提供者：手动传入人工验证后取得的真实 token。

作为浏览器 provider 的故障回退：用户在合法页面亲自完成验证后，从
DevTools 取新鲜 token，通过 --turnstile-token 或 config 传入。
"""

from __future__ import annotations

from shared.providers.base import TurnstileProvider


class MockTurnstileProvider(TurnstileProvider):
    """从配置/CLI 读取一个手动准备的 token。"""

    def __init__(self, token: str) -> None:
        self._token = (token or "").strip()

    def get_token(self, *, email: str = "", password: str = "") -> str:
        if not self._token:
            raise RuntimeError(
                "未提供 Turnstile token：请用 --turnstile-token 传入浏览器解出的 "
                "真实 token，或配置 config.turnstile.manual_token"
            )
        return self._token
