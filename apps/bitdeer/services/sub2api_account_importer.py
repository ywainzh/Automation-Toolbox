"""Sub2API 账号导入：注册拿到 bitdeer api_key 后，导入为 sub2api 的 apikey 账号。

完整 4 步流程（接口实测 2026-08-26 验证，见 memory/sub2api-account-import-flow.md）：
1. POST /api/v1/admin/accounts                 创建 apikey 账号（OpenAI 格式 + 强制 Chat Completions）
2. PUT  /api/v1/admin/accounts/{id}             用 group_ids 绑定 bitdeer 分组
3. POST /api/v1/admin/accounts/{id}/models/sync-upstream   拉取上游支持的模型列表
4. PUT  /api/v1/admin/accounts/{id}             把模型列表写入 credentials.model_mapping（必须重传 api_key）

安全约定：日志只记录账号 id、名称、分组名、模型数量；禁止记录 api_key、请求头。
"""

from __future__ import annotations

import logging
from typing import Iterable

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies

# Bitdeer 业务固定参数
_PLATFORM = "openai"
_ACCOUNT_TYPE = "apikey"
_BASE_URL = "https://api-inference.bitdeer.ai/v1"
# "Responses API 强制 Chat Completions" 对应的 extra 开关
_RESPONSES_MODE = "force_chat_completions"


class Sub2ApiAccountImportError(RuntimeError):
    """Sub2API 账号导入失败。"""


class Sub2ApiAccountImporter:
    """把 bitdeer api_key 导入为 sub2api 的 apikey 账号。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        group_name: str = "bitdeer",
        concurrency: int = 10,
        timeout: float = 60.0,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.group_name = str(group_name or "").strip() or "bitdeer"
        self.concurrency = int(concurrency)
        if self.concurrency <= 0:
            raise ValueError("concurrency 必须大于 0")
        self.timeout = timeout
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)
        self._session = requests.Session(impersonate="chrome146")
        proxies = resolve_proxies(self.proxy)
        if proxies:
            apply_proxies(self._session, proxies)
        # 隐藏 API 密钥，日志不打印请求头
        self._headers = {"x-api-key": api_key, "Content-Type": "application/json"}
        # 分组 id 懒加载：按 group_name 解析一次
        self._group_id: int | None = None

    # ---- 对外入口 ----

    def import_account(self, *, name: str, api_key: str) -> dict:
        """完整导入一个 bitdeer apikey 账号，返回最终账号信息。

        :param name: sub2api 上的账号名（建议用邮箱或 bitdeer-<邮箱前缀>）
        :param api_key: bitdeer 注册流程拿到的 api_key
        """
        if not api_key:
            raise Sub2ApiAccountImportError("api_key 为空，无法导入")

        self.logger.info("开始导入 sub2api 账号: 名称=%s", name)

        # 1. 创建账号
        account_id = self._create_account(name=name, api_key=api_key)
        self.logger.info("sub2api 账号已创建: id=%s, 名称=%s", account_id, name)

        # 2. 绑定 bitdeer 分组
        group_id = self._resolve_group_id()
        self._bind_group(account_id, group_id)
        self.logger.info("已绑定分组: 账号id=%s, 分组=%s(id=%s)", account_id, self.group_name, group_id)

        # 3 + 4. 同步上游模型 → 写入 model_mapping
        models = self._sync_upstream_models(account_id)
        self.logger.info("上游模型已同步: 账号id=%s, 模型数=%d", account_id, len(models))
        self._write_model_mapping(account_id, api_key=api_key, models=models)

        # 最终查询返回
        final = self._get_account(account_id)
        self.logger.info(
            "导入完成: 账号id=%s, model_mapping=%d, responses=%s, 分组=%s",
            account_id,
            len((final.get("credentials") or {}).get("model_mapping") or {}),
            (final.get("extra") or {}).get("openai_responses_mode"),
            self.group_name,
        )
        return final

    # ---- 步骤实现 ----

    def _create_account(self, *, name: str, api_key: str) -> int:
        """步骤1：创建 apikey 账号，返回账号 id。"""
        body = {
            "name": name,
            "platform": _PLATFORM,
            "type": _ACCOUNT_TYPE,
            "concurrency": self.concurrency,
            "credentials": {
                "base_url": _BASE_URL,
                "api_key": api_key,
            },
            "extra": {
                "openai_responses_mode": _RESPONSES_MODE,
            },
        }
        data = self._post("/api/v1/admin/accounts", body)
        account_id = data.get("id")
        if account_id is None:
            raise Sub2ApiAccountImportError(f"创建账号响应缺少 id: {data}")
        return int(account_id)

    def _bind_group(self, account_id: int, group_id: int) -> None:
        """步骤2：用 group_ids 绑定分组。

        注意：PUT 的 account_groups/groups 字段无效，只有 group_ids 生效。
        """
        self._put(f"/api/v1/admin/accounts/{account_id}", {"group_ids": [group_id]})

    def _sync_upstream_models(self, account_id: int) -> list[str]:
        """步骤3：拉取上游模型列表（仅返回，不落库）。"""
        data = self._post(f"/api/v1/admin/accounts/{account_id}/models/sync-upstream", {})
        models = data.get("models") or []
        if not models:
            raise Sub2ApiAccountImportError(
                f"上游模型同步返回空列表: 账号id={account_id}（api_key 可能无效）"
            )
        return list(models)

    def _write_model_mapping(self, account_id: int, *, api_key: str, models: Iterable[str]) -> None:
        """步骤4：把模型列表写入 credentials.model_mapping。

        ⚠️ PUT credentials 是整体覆盖：必须同时重传 base_url + api_key，
        否则 api_key 会被清空（has_api_key 变 None）。model_mapping 把每个上游模型映射到自身。
        """
        mapping = {m: m for m in models}
        body = {
            "credentials": {
                "base_url": _BASE_URL,
                "api_key": api_key,
                "model_mapping": mapping,
            }
        }
        self._put(f"/api/v1/admin/accounts/{account_id}", body)

    # ---- 辅助 ----

    def _resolve_group_id(self) -> int:
        """按 group_name 解析分组 id（缓存首次结果）。"""
        if self._group_id is not None:
            return self._group_id
        data = self._get("/api/v1/admin/groups", params={"page_size": 100})
        items = data.get("items") or []
        for g in items:
            if (g.get("name") or "").strip() == self.group_name and g.get("platform") == _PLATFORM:
                self._group_id = int(g["id"])
                return self._group_id
        # 名字含中文可能乱码，兜底：按 platform=openai 里 name 含目标子串
        target = self.group_name.lower()
        for g in items:
            if g.get("platform") == _PLATFORM and target in (g.get("name") or "").lower():
                self._group_id = int(g["id"])
                return self._group_id
        names = [g.get("name") for g in items if g.get("platform") == _PLATFORM]
        raise Sub2ApiAccountImportError(
            f"未找到名为 {self.group_name!r} 的 openai 分组，可用分组: {names}"
        )

    def _get_account(self, account_id: int) -> dict:
        return self._get(f"/api/v1/admin/accounts/{account_id}")

    # ---- HTTP 封装 ----

    def _request(self, method: str, path: str, *, json_body=None, params=None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            response = self._session.request(
                method,
                url,
                headers=self._headers,
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
        except RequestException as e:
            raise Sub2ApiAccountImportError(f"{method} {path} 请求失败: {e}") from e
        if payload.get("code") not in (0, None):
            raise Sub2ApiAccountImportError(
                f"{method} {path} 返回错误: code={payload.get('code')} "
                f"message={payload.get('message')}"
            )
        return payload.get("data") or {}

    def _get(self, path: str, *, params=None) -> dict:
        return self._request("GET", path, params=params)

    def _post(self, path: str, body) -> dict:
        return self._request("POST", path, json_body=body)

    def _put(self, path: str, body) -> dict:
        return self._request("PUT", path, json_body=body)

    def close(self) -> None:
        self._session.close()


__all__ = ["Sub2ApiAccountImportError", "Sub2ApiAccountImporter"]
