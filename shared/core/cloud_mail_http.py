"""Cloud Mail 邮箱服务 HTTP 客户端：唯一直接接触 Cloud Mail 上游接口的模块。

与 ``core/mail_http.py``（微软邮箱服务客户端）平行，但鉴权方式不同：
- Cloud Mail 用 ``Authorization: <token>``，token 是登录后取得的管理员/
  公开接口 token，**不加 Bearer 前缀**；
- token 懒加载缓存一次，收到 401（含 HTTP 401 与 HTTP 200 里的业务
  code=401）才重新登录刷新后重试一次；
- 上游登录 token 存在约数秒的生效延迟，新登录后先等待
  ``login_cooldown`` 秒再发业务请求；
- 上游只认小写 ``authorization`` header 名（curl 大小写不敏感，但
  curl_cffi 敏感，实测大写 ``Authorization`` 会 401）；
- 上游响应是自定义信封，业务数据可能在 ``data/result/payload/body`` 下，
  成功码兼容 ``code`` 为空 / ``"200"`` / ``"0"``。

不关心业务语义，只负责 HTTP、token 管理、信封解包与错误映射。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies

# 5xx / 429 等可重试状态码（与 mail_http 一致的策略，另外 401 有专门刷新逻辑）
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_IMPERSONATE_CANDIDATES = ("chrome146", "chrome136", "chrome", "chrome116")

# token 兼容字段（含嵌套在 data/result/payload/body 里的情况）
_TOKEN_KEYS = ("token", "jwt", "accessToken", "authorization")
# 业务数据信封字段顺序
_DATA_KEYS = ("data", "result", "payload", "body")


class CloudMailApiError(RuntimeError):
    """Cloud Mail 请求失败（参数错误 / 网络失败 / 服务端错误）。"""


class CloudMailAuthError(CloudMailApiError):
    """登录失败或 token 刷新后仍 401：管理员账号密码可能无效。"""


class _BusinessUnauthorized(Exception):
    """内部标记：上游在 HTTP 200 里返回业务 code=401。

    上游的鉴权失败习惯返回 HTTP 200 + ``{"code":401,...}``（而不是 HTTP 401），
    且登录刚取得的 token 存在数秒生效延迟。``request_json`` 捕获此异常后
    走 token 刷新 + 冷却重试。
    """


def _extract_token(payload: Any) -> str | None:
    """从任意结构的响应中提取 token（兼容 data/result 下钻）。"""
    if isinstance(payload, dict):
        for key in _TOKEN_KEYS:
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key in _DATA_KEYS:
            val = payload.get(key)
            if isinstance(val, (dict, list)):
                found = _extract_token(val)
                if found:
                    return found
    return None


# 业务数据信封字段顺序（文档：可能套在 data/result/payload/body 下）
_DATA_KEYS = ("data", "result", "payload", "body")
# 响应中的元数据键，抽取业务数据时剥离
_META_KEYS = ("code", "msg", "message", "success", "status", "ok")


def _drop_meta(data: dict) -> dict:
    """去掉 code/msg 等元数据键，只留业务字段。"""
    return {k: v for k, v in data.items() if k not in _META_KEYS}


def _extract_business(data: Any) -> dict:
    """从信封里取出业务数据 dict（剥离元数据键）。

    优先取 data/result/payload/body 中的 dict；否则返回去掉
    code/msg/message/success 后的顶层字段。
    """
    if isinstance(data, dict):
        for key in _DATA_KEYS:
            val = data.get(key)
            if isinstance(val, dict):
                return _drop_meta(val)
        return _drop_meta(data)
    return {}


def _is_ok(data: dict) -> bool:
    """成功码检查：code 为空 / "200" / "0" 视为成功。"""
    code = data.get("code")
    if code is None or code == "":
        return True
    if isinstance(code, (int, float)):
        return int(code) in (200, 0)
    return str(code) in ("200", "0")


class CloudMailHttpClient:
    """curl_cffi 轻量封装，专用于 Cloud Mail 上游接口。"""

    def __init__(
        self,
        *,
        base_url: str = "",
        admin_email: str = "",
        admin_password: str = "",
        timeout: float = 30.0,
        retries: int = 3,
        backoff: float = 1.0,
        impersonate: str = "chrome146",
        login_cooldown: float = 5.0,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        if not admin_email.strip() or not admin_password.strip():
            raise ValueError(
                "Cloud Mail 管理员邮箱/密码不能为空；"
                "请在本机 config.yaml 的 email_verification.cloud_mail 段填写"
            )
        self.base_url = base_url.rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError(f"Cloud Mail base_url 非法: {self.base_url!r}")
        self._admin_email = admin_email.strip()
        self._admin_password = admin_password
        self.timeout = float(timeout)
        self.retries = max(1, int(retries))
        self.backoff = float(backoff)
        self.login_cooldown = float(login_cooldown)
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)
        self._admin_token: str | None = None
        self._public_token: str | None = None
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

    # ---- 对外 ----

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        use_admin: bool = False,
    ) -> dict:
        """发请求并解包出业务数据 dict。

        - token 懒加载：首次请求前取一次对应 token 缓存；
        - 收到 401（HTTP 401 或 HTTP 200 里的业务 code=401）时刷新对应
          token、冷却后重试一次，仍失败抛 CloudMailAuthError；
        - 5xx / 429 / 网络异常按 retries 指数退避重试；
        - 返回 ``_extract_business`` 解包后的业务 dict。
        """
        token_key = "admin" if use_admin else "public"

        for token_attempt in range(2):  # 首次 + 401 刷新后的重试
            token = self._ensure_token(token_key)
            max_attempts = self.retries
            for attempt in range(1, max_attempts + 1):
                try:
                    response = self._session.request(
                        method=method.upper(),
                        url=self.base_url + path,
                        params=params,
                        json=json_body,
                        headers={"authorization": token},
                        timeout=self.timeout,
                    )
                    if response.status_code == 401:
                        if token_attempt == 0:
                            self.logger.warning(
                                "Cloud Mail 鉴权失效(HTTP 401)，刷新 %s token 重试",
                                token_key,
                            )
                            self._clear_token(token_key)
                            break  # 跳出内层，进入外层刷新循环
                        raise CloudMailAuthError(
                            "Cloud Mail 鉴权失败：刷新 token 后仍返回 HTTP 401，"
                            "请检查管理员邮箱/密码"
                        )
                    if response.status_code in _RETRYABLE_STATUS:
                        if attempt < max_attempts:
                            self._backoff_sleep(
                                attempt, exc=f"HTTP {response.status_code}"
                            )
                            continue
                    try:
                        return self._parse(response)
                    except _BusinessUnauthorized:
                        if token_attempt == 0:
                            self.logger.warning(
                                "Cloud Mail 鉴权失效(业务 401)，"
                                "刷新 %s token 重试",
                                token_key,
                            )
                            self._clear_token(token_key)
                            break  # 跳出内层，进入外层刷新循环
                        raise CloudMailAuthError(
                            "Cloud Mail 鉴权失败：刷新 token 后仍返回业务 401，"
                            "请检查管理员邮箱/密码"
                        )
                except CloudMailApiError:
                    raise
                except RequestException as e:
                    if attempt >= max_attempts:
                        raise CloudMailApiError(
                            f"Cloud Mail 网络请求失败: {e}"
                        ) from e
                    self._backoff_sleep(attempt, exc=str(e))
                except Exception as e:
                    raise CloudMailApiError(f"Cloud Mail 请求异常: {e}") from e
            else:
                # 内层正常循环结束（没有 break）：应已在 return/raise 中退出
                break

        raise CloudMailAuthError("Cloud Mail token 刷新后仍未成功")

    def close(self) -> None:
        self._session.close()

    # ---- token 管理 ----

    def _ensure_token(self, key: str) -> str:
        token = self._admin_token if key == "admin" else self._public_token
        if token:
            return token
        fresh = self._login(key)
        if key == "admin":
            self._admin_token = fresh
        else:
            self._public_token = fresh
        return fresh

    def _clear_token(self, key: str) -> None:
        if key == "admin":
            self._admin_token = None
        else:
            self._public_token = None

    def _login(self, key: str) -> str:
        path = "/api/login" if key == "admin" else "/api/public/genToken"
        body = {"email": self._admin_email, "password": self._admin_password}
        # 登录路径不走鉴权头（token 还没拿到）
        try:
            response = self._session.request(
                method="POST",
                url=self.base_url + path,
                json=body,
                timeout=self.timeout,
            )
        except RequestException as e:
            raise CloudMailApiError(f"Cloud Mail 登录请求失败: {e}") from e
        if response.status_code != 200:
            raise CloudMailAuthError(
                f"Cloud Mail 登录失败 (HTTP {response.status_code})"
            )
        data = self._parse(response)
        token = _extract_token(data)
        if not token:
            raise CloudMailAuthError(
                f"Cloud Mail 登录响应缺少 token（{path}）"
            )
        # 上游 token 存在数秒生效延迟：新 token 登录后先等待再发业务请求，
        # 否则 user/list 会返回业务 code=401「Authentication has expired」。
        if self.login_cooldown > 0:
            self.logger.debug(
                "Cloud Mail 新 %s token 待生效，等待 %.1fs",
                key,
                self.login_cooldown,
            )
            time.sleep(self.login_cooldown)
        return token

    # ---- 响应处理 ----

    def _parse(self, response: requests.Response) -> dict:
        try:
            data = response.json()
        except ValueError as e:
            raise CloudMailApiError(
                f"Cloud Mail 响应不是合法 JSON (status={response.status_code}): "
                f"{response.text[:200]}"
            ) from e
        if not isinstance(data, dict):
            raise CloudMailApiError(
                f"Cloud Mail 响应不是 JSON 对象 (status={response.status_code})"
            )
        if not _is_ok(data):
            code = data.get("code")
            # 业务 401：token 未生效/已过期，交给 request_json 走刷新重试
            if code == 401 or str(code) == "401":
                raise _BusinessUnauthorized(
                    str(data.get("msg") or data.get("message") or data)[:200]
                )
            msg = str(data.get("msg") or data.get("message") or data)[:200]
            raise CloudMailApiError(
                f"Cloud Mail 业务失败 (code={code}): {msg}"
            )
        business = _extract_business(data)
        if not isinstance(business, dict):
            raise CloudMailApiError(
                f"Cloud Mail 响应缺少业务数据 (status={response.status_code})"
            )
        return business

    def _backoff_sleep(self, attempt: int, *, exc: str) -> None:
        delay = self.backoff * (2 ** (attempt - 1))
        self.logger.warning(
            "Cloud Mail 请求失败将重试 (%d/%d, 等待 %.1fs): %s",
            attempt,
            self.retries,
            delay,
            exc[:120],
        )
        time.sleep(delay)


__all__ = [
    "CloudMailApiError",
    "CloudMailAuthError",
    "CloudMailHttpClient",
]