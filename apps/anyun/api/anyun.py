"""AnyunVPN iOS 客户端接口封装：唯一直接接触 api.anyunvpn.com 的模块。

不复用 ``shared/core/client.py`` 的 ApiClient：那个客户端固定注入
Chrome/Windows 的 ``sec-ch-ua`` 与 ``origin: dashboard.proxyscrape.com``，
且 headers 只能 update 不能删键，混进 iOS 原生 app 的请求里必然露馅。
curl_cffi 也刻意不开 ``impersonate``——UA 写着 CFNetwork/Darwin，
再套一层 Chrome 的 TLS 指纹反而自相矛盾。

上游特征（都踩过）：
- 业务信封是 HTTP 200 + ``{"code": 200, "data": {...}}``，两层都要判；
- 响应字节里混有 NUL 和非法 UTF-8 序列，必须先 ``errors="ignore"``
  解码再剔除 ``\\x00`` 才能喂 json.loads；
- ``Accept-Encoding`` 不能带 ``br``，上游的 brotli 响应解不开；
- ``nodeList`` 的 body 必须是空串而非 ``{}``，与原始 app 的 JS 一致。
"""

from __future__ import annotations

import json
import logging
import random
import time
from typing import Any

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies

BASE_URL = "https://api.anyunvpn.com"
USER_AGENT = "evvpn/7 CFNetwork/1402.0.8 Darwin/22.2.0"
DEVICE_NAME = "iPhone13,4"
OS_VERSION = "16.2"
DEVICE_TYPE = "ios"

_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}

_LOGGER = logging.getLogger(__name__)


class AnyunApiError(RuntimeError):
    """AnyunVPN 接口调用失败（网络异常、HTTP 非 200 或业务 code 非 200）。"""


def generate_device_uid() -> str:
    """生成 32 位十六进制设备 UID，与 iOS app 的取值域一致。"""
    return "".join(random.choices("0123456789abcdef", k=32))


def mask_token(token: str) -> str:
    """token 只在日志里露前 8 位加长度，全量仅写进产物文件。"""
    value = str(token or "")
    if not value:
        return "<empty>"
    return f"{value[:8]}…(len={len(value)})"


def parse_body(raw: bytes) -> Any:
    """把上游的脏字节解析成 JSON。

    上游会在响应里夹带 NUL 与非法 UTF-8 序列，直接 ``resp.json()`` 会炸。
    """
    text = raw.decode("utf-8", errors="ignore").replace("\x00", "")
    return json.loads(text)


class AnyunClient:
    """一个实例代表一台虚拟 iOS 设备：登录拿 token，再用 token 拉节点。"""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        device_uid: str = "",
        device_name: str = DEVICE_NAME,
        os_version: str = OS_VERSION,
        device_type: str = DEVICE_TYPE,
        user_agent: str = USER_AGENT,
        timeout: float = 15.0,
        retries: int = 3,
        backoff: float = 1.0,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = str(base_url or BASE_URL).rstrip("/")
        self.device_uid = device_uid or generate_device_uid()
        self.device_name = device_name
        self.os_version = os_version
        self.device_type = device_type
        self.user_agent = user_agent
        self.timeout = float(timeout)
        self.retries = max(1, int(retries))
        self.backoff = float(backoff)
        self.log = logger or _LOGGER
        self.token = ""

        self._session = requests.Session()
        apply_proxies(self._session, resolve_proxies(proxy))

    def close(self) -> None:
        try:
            self._session.close()
        except Exception as exc:
            self.log.debug("关闭 Anyun session 失败: %s", exc)

    def __enter__(self) -> "AnyunClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _headers(self, *, authed: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "Accept-Language": "zh-CN,zh-Hans;q=0.9",
            "Connection": "keep-alive",
            # 刻意不带 br：上游的 brotli 响应解不开
            "Accept-Encoding": "gzip, deflate",
        }
        if authed:
            headers["X-Token"] = self.token
            headers["x-platform"] = self.device_type
        return headers

    def _post(self, path: str, *, authed: bool, json_body: Any = None, raw_body: str | None = None) -> dict:
        """POST 并解包业务信封；HTTP 与 ``code`` 两层都判过才返回 ``data``。"""
        url = f"{self.base_url}{path}"
        headers = self._headers(authed=authed)
        body = {"data": raw_body} if raw_body is not None else {"json": json_body}
        last_error = ""
        for attempt in range(1, self.retries + 1):
            try:
                response = self._session.post(url, headers=headers, timeout=self.timeout, **body)
            except RequestException as exc:
                last_error = f"网络异常: {exc}"
            else:
                if response.status_code in _RETRYABLE_STATUS:
                    last_error = f"HTTP {response.status_code}"
                else:
                    return self._unwrap(path, response)
            if attempt < self.retries:
                delay = self.backoff * attempt
                self.log.warning("%s 第 %d/%d 次失败（%s），%.1fs 后重试",
                                 path, attempt, self.retries, last_error, delay)
                time.sleep(delay)
        raise AnyunApiError(f"{path} 连续 {self.retries} 次失败: {last_error}")

    def _unwrap(self, path: str, response) -> dict:
        try:
            payload = parse_body(response.content)
        except json.JSONDecodeError as exc:
            preview = response.content[:200].hex() if response.content else "(空)"
            raise AnyunApiError(f"{path} 响应不是合法 JSON: {exc}；前 200 字节 HEX: {preview}") from exc
        if not isinstance(payload, dict):
            raise AnyunApiError(f"{path} 响应结构异常: {type(payload).__name__}")
        code = payload.get("code")
        if response.status_code != 200 or code != 200:
            message = payload.get("msg") or payload.get("message") or ""
            raise AnyunApiError(f"{path} 失败: HTTP {response.status_code} code={code} {message}".strip())
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def device_login(self) -> str:
        """匿名设备登录，成功后 token 记在实例上供后续调用使用。"""
        data = self._post(
            "/api/user/auth/deviceLogin",
            authed=False,
            json_body={
                "deviceName": self.device_name,
                "deviceUid": self.device_uid,
                "osVersion": self.os_version,
                "deviceType": self.device_type,
            },
        )
        token = str(data.get("token") or "")
        if not token:
            raise AnyunApiError("设备登录成功但响应里没有 token")
        self.token = token
        self.log.info("设备 %s 登录成功，token %s", self.device_uid, mask_token(token))
        return token

    def node_list(self) -> list[dict]:
        if not self.token:
            raise AnyunApiError("尚未登录，无法获取节点列表")
        # body 必须是空串：上游对 {} 不认，与原始 app 的 JS 保持一致
        data = self._post("/api/user/node/nodeList", authed=True, raw_body="")
        nodes = data.get("nodes")
        return [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []

    def connect(self, node_id: Any) -> list[str]:
        if not self.token:
            raise AnyunApiError("尚未登录，无法获取节点链接")
        data = self._post("/api/user/node/connect", authed=True, json_body={"nodeId": node_id})
        links = data.get("links")
        return [str(link) for link in links if link] if isinstance(links, list) else []


__all__ = [
    "BASE_URL",
    "DEVICE_NAME",
    "DEVICE_TYPE",
    "OS_VERSION",
    "USER_AGENT",
    "AnyunApiError",
    "AnyunClient",
    "generate_device_uid",
    "mask_token",
    "parse_body",
]
