"""Mock 邮箱验证码提供者：三种取码途径（配置化）。

1. 直接给码：config ``email_verification.manual_code``（或 CLI --verify-code）
2. 轮询文件：config ``email_verification.code_file``，读取文件内容作为验证码
3. 手动输入：stdin 交互输入

接入专门邮箱服务后，用 providers/email_verification/http.py 的 HTTP 实现替代。
"""

from __future__ import annotations

import time

from shared.utils.logger import get_logger

from shared.providers.base import VerificationCodeProvider


class MockVerificationCodeProvider(VerificationCodeProvider):
    """人工/文件方式的验证码获取。"""

    def __init__(
        self,
        *,
        manual_code: str = "",
        code_file: str = "",
        poll_interval: float = 5.0,
    ) -> None:
        self._manual_code = (manual_code or "").strip()
        self._code_file = code_file
        self._poll_interval = poll_interval
        self._logger = get_logger(self.__class__.__name__)

    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        # 1) 直接给码
        if self._manual_code:
            return self._manual_code

        # 2) 轮询文件
        if self._code_file:
            return self._wait_file(email, timeout)

        # 3) stdin 手动输入
        self._logger.info("请查收 %s 的验证邮件，输入验证码（Enter 确认）:", email)
        code = input("> ").strip()
        if not code:
            raise RuntimeError("未输入验证码")
        return code

    def _wait_file(self, email: str, timeout: float) -> str:
        self._logger.info(
            "等待验证码写入文件 %s (超时 %.0fs, 轮询间隔 %.0fs)",
            self._code_file,
            timeout,
            self._poll_interval,
        )
        deadline = time.monotonic() + timeout
        last: str | None = None
        while time.monotonic() < deadline:
            try:
                with open(self._code_file, "r", encoding="utf-8") as f:
                    content = f.read().strip()
            except OSError:
                content = ""
            if content and content != last:
                return content
            last = content
            time.sleep(self._poll_interval)
        raise TimeoutError(f"等待验证码超时 ({timeout}s): {email}")
