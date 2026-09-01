"""curl_cffi 客户端封装：唯一直接接触 curl_cffi 的模块。

职责：
- Session 工厂（impersonate 浏览器指纹，自动探测/回退）
- 从 ProxyPool 为每次请求选择代理（失败时自动切换，绝不静默直连）
- Bearer token 注入（注册后 set_token，后续请求自动带 Authorization）
- 网络层指数退避重试（网络异常 / 429 / 5xx）
- 响应便捷解析（json / text）

上层 api 模块只依赖本模块的 ApiClient，不直接 import curl_cffi。
"""

import logging
import time
from typing import Any

from curl_cffi import requests
from curl_cffi.curl import CurlMime
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies
from shared.core.proxy_pool import ProxyPool
from shared.models.credential import ProxyCredential

# 指纹候选：优先 Chrome 146（curl_cffi 0.16.0 支持的最高 chrome），
# 探测失败逐级回退到 chrome。
_IMPERSONATE_CANDIDATES = ("chrome146", "chrome136", "chrome", "chrome116")

# 网络异常与可重试的状态码；407 明确需要切换代理。
_RETRYABLE_STATUS = {407, 408, 429, 500, 502, 503, 504}


class ApiHttpError(RuntimeError):
    """上游返回非 2xx；保留状态码与完整响应体便于定位。"""

    def __init__(self, message: str, *, status_code: int, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class ApiClient:
    """curl_cffi Session 封装：统一指纹、超时、重试、Bearer 注入。"""

    def __init__(
        self,
        *,
        base_url: str = "https://dashboard.proxyscrape.com/v2",
        impersonate: str = "chrome146",
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 1.0,
        http_version: str = "",
        proxy_pool: ProxyPool | None = None,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.http_version = http_version  # "" | "1.1" | "2"；本地测试用 "1.1"
        self.proxy_pool = proxy_pool
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)
        self._token: str | None = None
        self._next_proxy: ProxyCredential | None = None
        # 构造 Session 时探测可用的指纹值；通过 proxies 参数透传默认代理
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
                s = requests.Session(impersonate=imp)
                if self.http_version:
                    from curl_cffi.const import CurlHttpVersion

                    s.http_version = {
                        "1.1": CurlHttpVersion.V1_1,
                        "2": CurlHttpVersion.V2_0,
                    }.get(self.http_version)
                self.logger.info("已启用浏览器指纹 impersonate=%s", imp)
                proxies = resolve_proxies(self.proxy)
                if proxies:
                    apply_proxies(s, proxies)
                return s
            except Exception as e:  # 指纹不可用，尝试下一个
                last_err = e
        raise RuntimeError(f"所有 impersonate 指纹均不可用: {last_err}")

    def set_token(self, token: str) -> None:
        """设置 access_token，后续 request 自动带 Authorization: Bearer。"""
        self._token = token
        self.logger.debug("已注入 Bearer token")

    @property
    def token(self) -> str | None:
        return self._token

    def set_next_proxy(self, proxy: ProxyCredential) -> None:
        """指定下一次请求使用的池内代理，之后恢复正常轮询。

        Turnstile token 可能与浏览器出口 IP 绑定，因此注册流程会用此方法
        让紧随其后的 register 请求复用浏览器代理。
        """
        if self.proxy_pool is None:
            raise RuntimeError("未配置代理池，无法指定下一次请求代理")
        self.proxy_pool.ensure_valid()
        if not self.proxy_pool.contains(proxy):
            raise ValueError("指定的代理不属于当前代理池")
        self._next_proxy = proxy

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        data: dict | str | None = None,
        multipart: CurlMime | None = None,
        referer: str = "",
        extra_headers: dict | None = None,
    ) -> requests.Response:
        """发请求。

        :param multipart: 传 core.multipart.encode_multipart 的产物
        :param referer:   浏览器指纹头构建用，必填（空串则不加 referer）
        :param extra_headers: 额外请求头（如 content-type）
        """
        url = self.base_url + path
        headers = self._build_headers(referer, url, extra_headers)
        if data is not None and multipart is not None:
            raise ValueError("data 与 multipart 不能同时使用")

        max_attempts = max(1, int(self.retries))
        for attempt in range(1, max_attempts + 1):
            # acquire() 会在每次请求（以及每次重试）前检查 7 天有效期。
            # 如果池为空/过期，异常直接上抛，绝不退回真实网络出口。
            if self.proxy_pool is not None:
                self.proxy_pool.ensure_valid()
            if self._next_proxy is not None:
                proxy = self._next_proxy
                self._next_proxy = None
                if self.proxy_pool is None or not self.proxy_pool.contains(proxy):
                    raise RuntimeError("下一次请求指定的代理已不在当前代理池")
            else:
                proxy = self.proxy_pool.acquire() if self.proxy_pool else None
            try:
                request_kwargs = {
                    "method": method.upper(),
                    "url": url,
                    "params": params,
                    "data": data,
                    "multipart": multipart,
                    "headers": headers,
                    "timeout": self.timeout,
                }
                if proxy is not None:
                    request_kwargs["proxy"] = proxy.url
                    self.logger.debug(
                        "请求经代理 %s", self.proxy_pool.safe_label(proxy)
                    )

                response = self._session.request(
                    **request_kwargs,
                )

                if response.status_code in _RETRYABLE_STATUS:
                    self._report_proxy_failure(
                        proxy, f"HTTP {response.status_code}"
                    )
                    if attempt < max_attempts:
                        self._close_response(response)
                        self._backoff_sleep(
                            attempt, exc=f"HTTP {response.status_code}"
                        )
                        continue
                else:
                    self._report_proxy_success(proxy)
                return response
            except RequestException as e:
                self._report_proxy_failure(proxy, str(e))
                if attempt >= max_attempts:
                    raise
                self._backoff_sleep(attempt, exc=str(e))
            except Exception as e:
                self._report_proxy_failure(proxy, str(e))
                raise

        # 循环只会通过 return 或异常退出，保留防御性断言便于静态分析。
        raise RuntimeError("请求重试循环异常结束")

    def request_json(self, method: str, path: str, **kwargs) -> Any:
        """发请求并解析 JSON 响应。"""
        resp = self.request(method, path, **kwargs)
        if not (200 <= resp.status_code < 300):
            # 保留上游返回的完整错误信息，不吞进 raise_for_status 的裸状态码
            raise ApiHttpError(
                f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:500]}",
                status_code=resp.status_code,
                body=resp.text,
            )
        try:
            return resp.json()
        except ValueError as e:
            raise RuntimeError(
                f"响应不是合法 JSON (status={resp.status_code}): {resp.text[:200]}"
            ) from e

    def request_text(self, method: str, path: str, **kwargs) -> str:
        """发请求并返回纯文本响应体（如代理列表）。"""
        resp = self.request(method, path, **kwargs)
        if not (200 <= resp.status_code < 300):
            raise ApiHttpError(
                f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:500]}",
                status_code=resp.status_code,
                body=resp.text,
            )
        return resp.text

    def close(self) -> None:
        self._session.close()

    # ---- 内部 ----

    def _build_headers(self, referer: str, url: str, extra: dict | None) -> dict:
        from shared.core.headers import build_browser_headers

        headers = build_browser_headers(referer, url)
        if extra:
            headers.update(extra)
        if self._token:
            headers["authorization"] = f"Bearer {self._token}"
        return headers

    def _should_retry(self, exc: Exception, attempt: int) -> bool:
        """是否应重试：网络异常 + 可重试状态码（429/5xx）。"""
        if attempt >= self.retries:
            return False
        if isinstance(exc, RequestException):
            resp = getattr(exc, "response", None)
            if resp is not None and resp.status_code in _RETRYABLE_STATUS:
                return True
            # 连接/读取超时等网络错误
            return True
        return False

    def _report_proxy_success(self, proxy: ProxyCredential | None) -> None:
        if proxy is not None and self.proxy_pool is not None:
            self.proxy_pool.report_success(proxy)

    def _report_proxy_failure(
        self, proxy: ProxyCredential | None, reason: str
    ) -> None:
        if proxy is not None and self.proxy_pool is not None:
            self.proxy_pool.report_failure(proxy, reason=reason)

    @staticmethod
    def _close_response(response: requests.Response) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            close()

    def _backoff_sleep(self, attempt: int, *, exc: str) -> None:
        delay = self.backoff * (2 ** (attempt - 1))
        self.logger.warning(
            "请求失败将重试 (%d/%d, 等待 %.1fs): %s",
            attempt,
            self.retries,
            delay,
            exc[:120],
        )
        time.sleep(delay)
