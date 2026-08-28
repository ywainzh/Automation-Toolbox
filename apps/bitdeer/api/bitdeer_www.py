"""Bitdeer WWW API (www.bitdeer.ai) for API key management.

对应 www.bitdeer.ai.har 抓包：
- ``POST /api/auth/v1/GenerateAPIKey`` body ``{"name": "..."}``
  响应 ``{"apiKey": "", "key": {"id": ..., "name": ..., "apiKey": "<真实key>", ...}}``
  （真实 key 在 ``key.apiKey``，顶层 ``apiKey`` 可能为空，响应无 ``code`` 字段）
- ``POST /api/auth/v1/ListAPIKeys`` body ``{}`` 返回掩码后的 key 列表。
"""

from __future__ import annotations

import json
import logging

from apps.bitdeer.core.www_client import WwwApiClient


class BitdeerWwwApiError(RuntimeError):
    """Bitdeer WWW 接口返回业务错误。"""

    def __init__(self, message: str, *, code: int | None = None, msg: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.msg = msg


class BitdeerWwwApi:
    """WWW API 封装，用于API密钥管理。"""

    def __init__(
        self,
        client: WwwApiClient,
        *,
        locale: str = "zh",
        logger: logging.Logger | None = None,
    ) -> None:
        self.client = client
        self.locale = locale
        self.logger = logger or logging.getLogger(__name__)

    def _check_code(self, data: dict) -> dict:
        """业务码校验：www 接口有的带 code 字段、有的不带，统一容错。"""
        if "code" in data:
            code = data.get("code")
            if code != 2000:
                raise BitdeerWwwApiError(
                    f"接口返回业务错误 code={code} msg={data.get('msg')}",
                    code=code,
                    msg=str(data.get("msg") or ""),
                )
        return data

    def generate_api_key(
        self,
        name: str = "auto-generated",
    ) -> dict:
        """生成API密钥。成功返回 {"api_key": "...", "key_id": "..."}。"""
        body = {"name": name}
        data = self.client.request_json(
            "POST",
            "/api/auth/v1/GenerateAPIKey",
            json_body=body,
            referer="https://www.bitdeer.ai/zh/model/apikeys",
            extra_headers={
                "content-type": "application/json; charset=utf-8",
                "language": self.locale,
            },
        )
        if not isinstance(data, dict):
            raise BitdeerWwwApiError(f"生成API密钥响应不是对象: {str(data)[:200]}")
        self._check_code(data)
        key = data.get("key") or {}
        # 顶层 apiKey 与 key.apiKey 都可能出现，兼容两种响应
        api_key = str(data.get("apiKey") or key.get("apiKey") or "")
        if not api_key:
            raise BitdeerWwwApiError(
                f"生成API密钥成功但响应缺少 apiKey: {json.dumps(data, ensure_ascii=False)[:300]}"
            )
        return {
            "api_key": api_key,
            "key_id": str(key.get("id") or ""),
        }

    def list_api_keys(self) -> list[dict]:
        """列出 API 密钥（掩码后的）。返回 [] 表示尚无 key；请求失败抛异常。"""
        data = self.client.request_json(
            "POST",
            "/api/auth/v1/ListAPIKeys",
            json_body={},
            referer="https://www.bitdeer.ai/zh/model/apikeys",
            extra_headers={
                "content-type": "application/json; charset=utf-8",
                "language": self.locale,
            },
        )
        if not isinstance(data, dict):
            raise BitdeerWwwApiError(f"ListAPIKeys 响应不是对象: {str(data)[:200]}")
        self._check_code(data)
        keys = data.get("keys")
        if not isinstance(keys, list):
            raise BitdeerWwwApiError(f"ListAPIKeys 响应缺少 keys: {str(data)[:200]}")
        return keys