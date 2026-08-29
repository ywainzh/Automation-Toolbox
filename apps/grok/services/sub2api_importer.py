"""Sub2API 账号导入：grok 注册拿到 OAuth token 后，导入为 sub2api 的 oauth 账号。

与 bitdeer 侧（``apps/bitdeer/services/sub2api_account_importer.py``）走的是
**不同的接口**：

| | bitdeer | grok（本模块） |
|---|---|---|
| 接口 | ``POST /admin/accounts`` 逐个创建 | ``POST /admin/accounts/data`` 整包导入 |
| platform | ``openai`` | ``grok`` |
| type | ``apikey`` | ``oauth`` |
| 模型 | ``sync-upstream`` 拉上游 | ``model_mapping`` 写死 |
| 绑组 | ``PUT /accounts/{id}`` | ``check-mixed-channel`` → ``bulk-update`` |

四步流程（移植自 grok-register-panel/sub2api_uploader.py）：

1. ``POST /api/v1/admin/accounts/data``                导入（skip_default_group_bind）
2. ``GET  /api/v1/admin/accounts?search=<name>``       按名称精确反查 id
3. ``POST /api/v1/admin/accounts/check-mixed-channel`` + ``bulk-update``  绑分组
4. ``GET  /api/v1/admin/accounts/{id}``                核对

安全约定：日志只记录账号 id、名称、分组名、模型数量；
禁止记录 x-api-key、access_token、refresh_token。
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timezone

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from apps.grok.services.xai_oauth import CLIENT_ID, SCOPES, decode_jwt_payload
from shared.core.proxy import apply_proxies, resolve_proxies

# Grok 业务固定参数
_PLATFORM = "grok"
_ACCOUNT_TYPE = "oauth"
# Build/CLI token（scope 含 grok-cli:access）必须走 cli-chat-proxy，
# 默认的 api.x.ai/v1 是计费通道，会 402。
_BASE_URL = "https://cli-chat-proxy.grok.com/v1"
# 线上已有 grok 账号都带这个来源标记，保持一致便于筛选
_IMPORT_SOURCE = "cpa_json_xai"

# sub2api 侧的可用模型（自映射），与参考项目导出的账号逐字段一致
SUB2API_MODEL_MAPPING = {
    "composer-2.5": "composer-2.5",
    "grok": "grok",
    "grok-4.20-0309-non-reasoning": "grok-4.20-0309-non-reasoning",
    "grok-4.20-0309-reasoning": "grok-4.20-0309-reasoning",
    "grok-4.20-multi-agent-0309": "grok-4.20-multi-agent-0309",
    "grok-4.20-non-reasoning": "grok-4.20-non-reasoning",
    "grok-4.20-reasoning": "grok-4.20-reasoning",
    "grok-4.3": "grok-4.3",
    "grok-4.5": "grok-4.5",
    "grok-4.5-latest": "grok-4.5-latest",
    "grok-build": "grok-build",
    "grok-build-0.1": "grok-build-0.1",
    "grok-build-latest": "grok-build-latest",
    "grok-composer": "grok-composer",
    "grok-composer-2.5-fast": "grok-composer-2.5-fast",
    "grok-imagine": "grok-imagine",
    "grok-imagine-edit": "grok-imagine-edit",
    "grok-imagine-image": "grok-imagine-image",
    "grok-imagine-image-quality": "grok-imagine-image-quality",
    "grok-imagine-video": "grok-imagine-video",
    "grok-imagine-video-1.5": "grok-imagine-video-1.5",
    "grok-latest": "grok-latest",
}


class Sub2ApiGrokImportError(RuntimeError):
    """Sub2API grok 账号导入失败。"""


def _to_unix_seconds(value) -> int | None:
    """把 JWT exp / 时间字符串统一成 unix 秒（兼容毫秒、数字串、ISO）。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number // 1000) if number > 1_000_000_000_000 else int(number)
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
        return int(number // 1000) if number > 1_000_000_000_000 else int(number)
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def build_credentials(token: dict, *, email: str = "") -> dict:
    """OAuth token → sub2api credentials（字段顺序与线上已有账号一致）。"""
    access = str(token.get("access_token") or "")
    if not access:
        raise Sub2ApiGrokImportError("token 缺少 access_token")
    refresh = str(token.get("refresh_token") or "")
    id_token = str(token.get("id_token") or "")

    access_claims = decode_jwt_payload(access)
    id_claims = decode_jwt_payload(id_token) if id_token else {}

    client_id = str(access_claims.get("client_id") or "")
    if not client_id:
        aud = access_claims.get("aud")
        if isinstance(aud, str):
            client_id = aud
        elif isinstance(aud, list) and aud:
            client_id = str(aud[0])
    client_id = client_id or CLIENT_ID

    email = str(email or "").strip() or str(
        id_claims.get("email") or access_claims.get("email") or ""
    )
    scope = str(token.get("scope") or access_claims.get("scope") or "") or SCOPES

    expires_at = _to_unix_seconds(access_claims.get("exp"))
    if expires_at is None:
        try:
            expires_at = int(time.time()) + int(token.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_at = None

    creds: dict = {"access_token": access, "base_url": _BASE_URL, "client_id": client_id}
    if email:
        creds["email"] = email
    if expires_at is not None:
        creds["expires_at"] = expires_at
    if id_token:
        creds["id_token"] = id_token
    creds["model_mapping"] = dict(SUB2API_MODEL_MAPPING)
    if refresh:
        creds["refresh_token"] = refresh
    creds["scope"] = scope
    creds["token_type"] = str(token.get("token_type") or "Bearer") or "Bearer"
    return creds


def build_account_container(
    token: dict, *, name: str, email: str = "", concurrency: int = 10, priority: int = 1
) -> dict:
    """单账号的 ``sub2api-data`` 容器，可直接 POST 到导入数据接口。"""
    name = str(name or "").strip()
    if not name:
        raise Sub2ApiGrokImportError("账号名为空，无法导入")
    email = str(email or "").strip()

    extra: dict = {}
    if email:
        extra["email"] = email
    extra["import_source"] = _IMPORT_SOURCE

    return {
        "type": "sub2api-data",
        "version": 1,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "proxies": [],
        "accounts": [
            {
                "name": name,
                "platform": _PLATFORM,
                "type": _ACCOUNT_TYPE,
                "credentials": build_credentials(token, email=email),
                "extra": extra,
                "concurrency": int(concurrency),
                "priority": int(priority),
                "rate_multiplier": 1,
                "auto_pause_on_expired": True,
            }
        ],
    }


class Sub2ApiGrokImporter:
    """把 grok OAuth token 导入为 sub2api 的 oauth 账号。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        group_name: str = "Grok",
        concurrency: int = 10,
        timeout: float = 60.0,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("sub2api.base_url 无效")
        self.api_key = str(api_key or "").strip()
        if not self.api_key:
            raise ValueError("sub2api.api_key 为空")
        self.group_name = str(group_name or "").strip() or "Grok"
        self.concurrency = int(concurrency)
        if self.concurrency <= 0:
            raise ValueError("concurrency 必须大于 0")
        self.timeout = float(timeout)
        self.logger = logger or logging.getLogger(__name__)
        self._session = requests.Session(impersonate="chrome146")
        proxies = resolve_proxies(str(proxy or "").strip())
        if proxies:
            apply_proxies(self._session, proxies)
        # 隐藏 API 密钥，日志不打印请求头
        self._headers = {"x-api-key": self.api_key, "Content-Type": "application/json"}
        self._group_id: int | None = None

    # ---- 对外入口 ----

    def import_account(self, token: dict, *, name: str, email: str = "") -> dict:
        """整包导入一个 grok oauth 账号并绑定分组，返回 sub2api 上的账号信息。"""
        container = build_account_container(
            token, name=name, email=email, concurrency=self.concurrency
        )
        self.logger.info("开始导入 sub2api grok 账号: 名称=%s", name)

        # 1. 整包导入（不绑定默认分组，稍后显式绑到目标分组）
        result = self._import_data(container, name=name)
        failed = int(result.get("account_failed") or 0)
        if failed:
            errors = json.dumps(result.get("errors") or [], ensure_ascii=False)[:300]
            raise Sub2ApiGrokImportError(f"导入失败 account_failed={failed}: {errors}")

        # 2. 按名称精确反查账号 id
        account_id = self._find_account_id(name)
        self.logger.info("sub2api 账号已导入: id=%s, 名称=%s", account_id, name)

        # 3. 绑定分组
        group_id = self._resolve_group_id()
        self._bind_group(account_id, group_id, name=name)
        self.logger.info(
            "已绑定分组: 账号id=%s, 分组=%s(id=%s)", account_id, self.group_name, group_id
        )

        # 4. 核对
        final = self._get_account(account_id)
        self.logger.info(
            "导入完成: 账号id=%s, platform=%s, type=%s, 并发=%s, model_mapping=%d, 分组=%s",
            account_id,
            final.get("platform"),
            final.get("type"),
            final.get("concurrency"),
            len((final.get("credentials") or {}).get("model_mapping") or {}),
            final.get("group_ids") or [group_id],
        )
        return final

    # ---- 步骤实现 ----

    def _import_data(self, container: dict, *, name: str) -> dict:
        """步骤1：POST 导入数据接口。批次唯一值同时作为 Idempotency-Key。"""
        body = {"data": container, "skip_default_group_bind": True}
        idempotency_key = f"grok-{secrets.token_hex(6)}"
        payload = self._request(
            "POST",
            "/api/v1/admin/accounts/data",
            json_body=body,
            headers={"Idempotency-Key": idempotency_key},
        )
        return payload.get("data") or {}

    def _find_account_id(self, name: str) -> int:
        """步骤2：按名称查询后精确匹配，避免 search 模糊命中别的账号。"""
        payload = self._request(
            "GET",
            "/api/v1/admin/accounts",
            params={"page": 1, "page_size": 1000, "search": name},
        )
        items = (payload.get("data") or {}).get("items") or []
        matches = [a for a in items if str(a.get("name") or "") == name]
        if not matches:
            raise Sub2ApiGrokImportError(f"导入后未找到账号: {name}")
        return int(matches[0]["id"])

    def _bind_group(self, account_id: int, group_id: int, *, name: str) -> None:
        """步骤3：先查混合渠道风险，再 bulk-update 替换分组集合。"""
        payload = self._request(
            "POST",
            "/api/v1/admin/accounts/check-mixed-channel",
            json_body={
                "account_id": account_id,
                "platform": _PLATFORM,
                "group_ids": [group_id],
            },
        )
        if (payload.get("data") or {}).get("has_risk"):
            raise Sub2ApiGrokImportError(f"账号 {name} 绑定分组存在混合渠道风险，需人工确认")
        self._request(
            "POST",
            "/api/v1/admin/accounts/bulk-update",
            json_body={
                "account_ids": [account_id],
                "group_ids": [group_id],
                "confirm_mixed_channel_risk": False,
            },
        )

    def _get_account(self, account_id: int) -> dict:
        payload = self._request("GET", f"/api/v1/admin/accounts/{account_id}")
        return payload.get("data") or {}

    # ---- 辅助 ----

    def _resolve_group_id(self) -> int:
        """按 group_name 解析 grok 分组 id（缓存首次结果）。"""
        if self._group_id is not None:
            return self._group_id
        payload = self._request(
            "GET", "/api/v1/admin/groups/all", params={"platform": _PLATFORM}
        )
        groups = payload.get("data") or []
        target = self.group_name.strip().lower()
        for group in groups:
            if str(group.get("name") or "").strip().lower() == target:
                self._group_id = int(group["id"])
                return self._group_id
        names = [g.get("name") for g in groups]
        raise Sub2ApiGrokImportError(
            f"未找到名为 {self.group_name!r} 的 grok 分组，可用分组: {names}"
        )

    # ---- HTTP 封装 ----

    def _request(self, method: str, path: str, *, json_body=None, params=None, headers=None) -> dict:
        try:
            response = self._session.request(
                method,
                f"{self.base_url}{path}",
                headers={**self._headers, **(headers or {})},
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
            payload = response.json()
        except RequestException as exc:
            raise Sub2ApiGrokImportError(f"{method} {path} 请求失败: {exc}") from exc
        except ValueError as exc:
            raise Sub2ApiGrokImportError(f"{method} {path} 返回非 JSON") from exc
        if not isinstance(payload, dict):
            raise Sub2ApiGrokImportError(f"{method} {path} 返回结构异常")
        if response.status_code >= 400 or payload.get("code") not in (0, None):
            detail = json.dumps(payload, ensure_ascii=False)[:300]
            raise Sub2ApiGrokImportError(
                f"{method} {path} HTTP {response.status_code}: {detail}"
            )
        return payload

    def close(self) -> None:
        self._session.close()


__all__ = [
    "SUB2API_MODEL_MAPPING",
    "Sub2ApiGrokImportError",
    "Sub2ApiGrokImporter",
    "build_account_container",
    "build_credentials",
]
