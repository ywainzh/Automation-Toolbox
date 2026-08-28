"""Bitdeer WWW API client (www.bitdeer.ai) with cookie support."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List

import curl_cffi.requests as requests


class WwwApiClientError(RuntimeError):
    """WWW API 客户端错误。"""


class WwwApiClient:
    """支持cookies的WWW API客户端。"""

    def __init__(
        self,
        base_url: str = "https://www.bitdeer.ai",
        timeout: float = 60.0,
        retries: int = 3,
        backoff: float = 1.0,
        cookies: List[Dict[str, Any]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.retries = int(retries)
        self.backoff = float(backoff)
        self.cookies = cookies or []
        self.logger = logger or logging.getLogger(__name__)
        self._session: requests.Session | None = None

    def _ensure_session(self) -> requests.Session:
        """确保session已创建并配置cookies。"""
        if self._session is None:
            self._session = requests.Session(
                impersonate="chrome146",
                timeout=self.timeout,
            )
            # curl_cffi 不直接支持 urllib3 的 Retry，所以我们在 request_json 中手动实现重试
            # 设置cookies（Playwright cookie 字典：name/value/domain/path/expires/...）
            for cookie in self.cookies:
                name = cookie.get("name")
                value = cookie.get("value")
                if name is None or value is None:
                    continue
                try:
                    self._session.cookies.set(
                        str(name),
                        str(value),
                        domain=cookie.get("domain", "") or None,
                        path=cookie.get("path", "/") or "/",
                    )
                except Exception as exc:
                    self.logger.warning("设置 cookie %s 失败: %s", name, exc)
        return self._session

    def request_json(
        self,
        method: str,
        path: str,
        *,
        data: str | None = None,
        json_body: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
        referer: str | None = None,
        extra_headers: dict | None = None,
    ) -> dict:
        """发送JSON请求，自动重试。"""
        session = self._ensure_session()
        url = self.base_url + path

        # 与 www.bitdeer.ai.har 对齐的浏览器指纹头（cookie 由 session 自动携带）
        all_headers: dict = {
            "origin": self.base_url,
            "referer": referer or self.base_url,
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
        }
        if extra_headers:
            all_headers.update(extra_headers)
        if headers:
            all_headers.update(headers)

        # 确保Content-Type
        if data is not None and "content-type" not in [k.lower() for k in all_headers.keys()]:
            all_headers["content-type"] = "application/json; charset=utf-8"

        last_exc = None
        for attempt in range(self.retries + 1):
            try:
                if json_body is not None:
                    resp = session.request(
                        method, url, json=json_body, params=params,
                        headers=all_headers or None
                    )
                else:
                    resp = session.request(
                        method, url, data=data, params=params,
                        headers=all_headers or None
                    )

                resp.raise_for_status()
                if resp.headers.get("content-type", "").startswith("application/json"):
                    return resp.json()
                else:
                    # 非JSON响应，尝试返回文本
                    return {"text": resp.text}

            except Exception as e:
                last_exc = e
                self.logger.warning(
                    "WWW API %s %s 失败 (尝试 %d/%d): %s",
                    method, path, attempt + 1, self.retries + 1, e
                )
                if attempt < self.retries:
                    time.sleep(self.backoff * (2 ** attempt))

        raise WwwApiClientError(f"WWW API 请求最终失败: {last_exc}")

    def close(self) -> None:
        """关闭session。"""
        if self._session is not None:
            self._session.close()
            self._session = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()