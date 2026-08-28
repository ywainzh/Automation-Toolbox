"""微软邮箱服务 HTTP 客户端：唯一直接接触邮箱服务接口的模块。

与 ``core/client.py``（ProxyScrape API 客户端）平行：
- 使用 curl_cffi 的浏览器指纹，但**不走 ProxyScrape 代理池**（邮箱服务是
  用户自有服务，出口不需要轮换代理）
- 每次请求带 ``x-mail-api-token`` 鉴权头
- 把 401 / 404 / 400 / 5xx 映射为明确异常，方便上层区分处理

不关心业务语义，只负责 HTTP 与错误映射。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies


class MailApiError(RuntimeError):
    """邮箱服务请求失败（参数错误 / 网络失败 / 服务端错误）。"""


class MailApiAuthError(MailApiError):
    """401：鉴权 key 无效或过期。"""


class MailAccountNotFoundError(MailApiError):
    """404：邮箱在邮箱服务中不存在（可能已被删除）。"""


_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_IMPERSONATE_CANDIDATES = ("chrome146", "chrome136", "chrome", "chrome116")


class MailHttpClient:
    """curl_cffi 轻量封装，专用于微软邮箱开放接口。"""

    def __init__(
        self,
        *,
        base_url: str = "https://mail.0222999.xyz",
        api_key: str = "",
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 1.0,
        impersonate: str = "chrome146",
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("邮箱服务 api_key 不能为空")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self.timeout = float(timeout)
        self.retries = max(1, int(retries))
        self.backoff = float(backoff)
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)
        self._session = self._build_session(impersonate)

    def _build_session(self, preferred: str) -> requests.Session:
        """按候选列表构造 Session，首个能成功构造的指纹胜出。"""
        candidates = [preferred]
        for c in _IMPERSONATE_CANDIDATES:
            if c not in candidates:
                candidates.append(c)
        last_err: Exception | None = None
        for imp in candidates:
            try:
                session = requests.Session(impersonate=imp)
                proxies = resolve_proxies(self.proxy)
                if proxies:
                    apply_proxies(session, proxies)
                return session
            except Exception as e:
                last_err = e
        raise RuntimeError(f"所有 impersonate 指纹均不可用: {last_err}")

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
    ) -> dict:
        """发请求并解析 JSON；失败按状态码映射异常。"""
        url = self.base_url + path
        headers = {"x-mail-api-token": self._api_key}

        max_attempts = self.retries
        for attempt in range(1, max_attempts + 1):
            try:
                response = self._session.request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
                if response.status_code in _RETRYABLE_STATUS:
                    if attempt < max_attempts:
                        self._backoff_sleep(
                            attempt, exc=f"HTTP {response.status_code}"
                        )
                        continue
                self._raise_for_status(response)
                return self._parse_json(response)
            except MailApiError:
                raise
            except RequestException as e:
                if attempt >= max_attempts:
                    raise MailApiError(f"邮箱服务网络请求失败: {e}") from e
                self._backoff_sleep(attempt, exc=str(e))
            except Exception as e:
                raise MailApiError(f"邮箱服务请求异常: {e}") from e

        raise RuntimeError("邮箱服务请求重试循环异常结束")

    def close(self) -> None:
        self._session.close()

    # ---- 内部 ----

    def _raise_for_status(self, response: requests.Response) -> None:
        status = response.status_code
        if status == 401:
            raise MailApiAuthError(
                "邮箱服务鉴权失败（401）：请检查 x-mail-api-token 是否正确"
            )
        if status == 404:
            raise MailAccountNotFoundError(
                "邮箱服务返回 404：该邮箱在邮箱系统中不存在"
            )
        if status >= 400:
            body = response.text[:200] if response.text else ""
            raise MailApiError(f"邮箱服务返回 HTTP {status}: {body}")

    @staticmethod
    def _parse_json(response: requests.Response) -> dict:
        try:
            data = response.json()
        except ValueError as e:
            raise MailApiError(
                f"邮箱服务响应不是合法 JSON (status={response.status_code}): "
                f"{response.text[:200]}"
            ) from e
        if not isinstance(data, dict):
            raise MailApiError(
                f"邮箱服务响应不是 JSON 对象 (status={response.status_code})"
            )
        return data

    def _backoff_sleep(self, attempt: int, *, exc: str) -> None:
        delay = self.backoff * (2 ** (attempt - 1))
        self.logger.warning(
            "邮箱服务请求失败将重试 (%d/%d, 等待 %.1fs): %s",
            attempt,
            self.retries,
            delay,
            exc[:120],
        )
        time.sleep(delay)


__all__ = [
    "MailApiError",
    "MailApiAuthError",
    "MailAccountNotFoundError",
    "MailHttpClient",
]
