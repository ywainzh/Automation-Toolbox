"""xAI OAuth Device Flow：把注册产出的 ``sso`` cookie 换成 OAuth token。

sub2api 上的 grok 账号是 ``type: "oauth"``，credentials 要的是 access_token /
refresh_token / id_token —— sso cookie 本身导不进去，必须先换一次 token。

只实现纯协议 Device Flow（不开浏览器），链路 6 个请求：

1. ``GET  accounts.x.ai/``            验 sso 是否有效
2. ``POST /oauth2/device/code``       申请 device_code / user_code
3. ``GET  verification_uri_complete`` 建立 consent 会话
4. ``POST /oauth2/device/verify``     提交 user_code
5. ``POST /oauth2/device/approve``    点「允许」（verify 已直达 done 时跳过）
6. ``POST /oauth2/token``             轮询换 token

移植自 grok-register-panel/sso_to_auth_json.py。参考项目的 ``cpa_token_mode``
默认就是 device_protocol，浏览器授权只是 GUI 里的可选项，故不移植；
Authorization Code + PKCE 回退（依赖易失效的 Next-Action ID 扫描）同样不移植。

安全约定：日志只记录 principal_id / user_code 前缀与 token 长度，
禁止打印 sso、access_token、refresh_token 全文。
"""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.parse

from curl_cffi import requests

from shared.core.proxy import apply_proxies, resolve_proxies

CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
OIDC_ISSUER = "https://auth.x.ai"
SCOPES = "openid profile email offline_access grok-cli:access api:access"

DEVICE_CODE_URL = f"{OIDC_ISSUER}/oauth2/device/code"
DEVICE_VERIFY_URL = f"{OIDC_ISSUER}/oauth2/device/verify"
DEVICE_APPROVE_URL = f"{OIDC_ISSUER}/oauth2/device/approve"
DEVICE_TOKEN_URL = f"{OIDC_ISSUER}/oauth2/token"
DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

DEVICE_DEFAULT_INTERVAL = 2
DEVICE_DEFAULT_EXPIRES = 1800
DEVICE_POLL_SECONDS = 20      # 轮询 token 的总时长上限
DEVICE_GRACE_SECONDS = 6      # invalid_grant 视作 pending 的宽限期

GROK_VERSION = "0.2.93"
GROK_TOKEN_UA = f"grok-pager/{GROK_VERSION} grok-shell/{GROK_VERSION} (linux; x86_64)"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

_FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Origin": "https://accounts.x.ai",
    "User-Agent": DEFAULT_UA,
}


class XaiOAuthError(RuntimeError):
    """sso → OAuth token 换取失败。"""


def decode_jwt_payload(token: str) -> dict:
    """解出 JWT 的 payload claims；格式不对返回空 dict。"""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        seg = parts[1]
        seg += "=" * (-len(seg) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _sso_principal_id(sso_cookie: str) -> str:
    """从 sso 的 JWT claims 取用户 id，approve 时要带上。"""
    claims = decode_jwt_payload(sso_cookie)
    for key in ("sub", "principal_id", "user_id", "uid", "id"):
        value = str(claims.get(key) or "").strip()
        if value:
            return value
    return ""


def _is_trusted_xai_url(raw: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(raw or "").strip())
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host == "x.ai" or host.endswith(".x.ai")


def _device_authorized(url: str = "", body: str = "") -> bool:
    if "/oauth2/device/done" in str(url or "").lower():
        return True
    body = str(body or "").lower()
    markers = (
        "device authorized",
        "you have authorized",
        "device is authorized",
        "authorization complete",
        "设备已授权",
        "已授权此设备",
    )
    return any(marker in body for marker in markers)


def _normalize_token_payload(token: dict) -> dict | None:
    if not isinstance(token, dict) or not token.get("access_token"):
        return None
    if not token.get("expires_in"):
        token["expires_in"] = 21600
    if not token.get("token_type"):
        token["token_type"] = "Bearer"
    return token


def new_sso_session(sso_cookie: str, *, proxy: str = ""):
    """创建带 sso cookie 的 curl_cffi Session。"""
    session = requests.Session(impersonate="chrome")
    proxies = resolve_proxies(str(proxy or "").strip())
    if proxies:
        apply_proxies(session, proxies)
    for domain in (".x.ai", "accounts.x.ai", "auth.x.ai", ".grok.com", "grok.com"):
        session.cookies.set("sso", sso_cookie, domain=domain)
        session.cookies.set("sso-rw", sso_cookie, domain=domain)
    return session


def _json_body(response) -> dict:
    try:
        payload = response.json()
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def request_device_code(session, *, logger: logging.Logger) -> dict:
    """申请 device_code / user_code。"""
    try:
        response = session.post(
            DEVICE_CODE_URL,
            data={"client_id": CLIENT_ID, "scope": SCOPES},
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": DEFAULT_UA,
            },
            timeout=20,
        )
    except Exception as exc:
        raise XaiOAuthError(f"device/code 请求异常: {exc}") from exc
    if not 200 <= response.status_code < 300:
        raise XaiOAuthError(f"device/code HTTP {response.status_code}")

    device = _json_body(response)
    device_code = str(device.get("device_code") or "").strip()
    user_code = str(device.get("user_code") or "").strip()
    if not device_code or not user_code:
        raise XaiOAuthError("device/code 响应缺少 device_code/user_code")

    try:
        interval = max(1, int(device.get("interval") or DEVICE_DEFAULT_INTERVAL))
    except (TypeError, ValueError):
        interval = DEVICE_DEFAULT_INTERVAL
    try:
        expires_in = max(30, int(device.get("expires_in") or DEVICE_DEFAULT_EXPIRES))
    except (TypeError, ValueError):
        expires_in = DEVICE_DEFAULT_EXPIRES

    complete = str(
        device.get("verification_uri_complete")
        or device.get("verification_url_complete")
        or ""
    ).strip()
    verification_uri = str(
        device.get("verification_uri") or device.get("verification_url") or ""
    ).strip()
    quoted = urllib.parse.quote(user_code)
    open_url = complete or (
        f"{verification_uri}?user_code={quoted}"
        if verification_uri
        else f"https://accounts.x.ai/oauth2/device?user_code={quoted}"
    )

    logger.info("已申请 device_code: user_code=%s, interval=%ds", user_code, interval)
    return {
        "device_code": device_code,
        "user_code": user_code,
        "interval": interval,
        "expires_in": expires_in,
        "open_url": open_url,
    }


def poll_device_token(
    session,
    device_code: str,
    *,
    interval: int = DEVICE_DEFAULT_INTERVAL,
    poll_seconds: float = DEVICE_POLL_SECONDS,
    grace_seconds: float = DEVICE_GRACE_SECONDS,
    logger: logging.Logger,
) -> dict:
    """轮询 device_code 换 access/refresh token。

    x.ai 在设备尚未授权时返的是 ``invalid_grant``，而不是 RFC 8628 规定的
    ``authorization_pending``；因此 ``grace_seconds`` 内把 invalid_grant 当
    pending 继续轮询，超出宽限期才判为终态失败。
    """
    device_code = str(device_code or "").strip()
    if not device_code:
        raise XaiOAuthError("device_code 为空")

    interval = max(1, min(2, int(interval or DEVICE_DEFAULT_INTERVAL)))
    started = time.monotonic()
    deadline = started + max(1.0, float(poll_seconds))
    grace_deadline = started + max(0.0, float(grace_seconds))
    last_error = ""

    while time.monotonic() < deadline:
        try:
            response = session.post(
                DEVICE_TOKEN_URL,
                data={
                    "grant_type": DEVICE_CODE_GRANT_TYPE,
                    "device_code": device_code,
                    "client_id": CLIENT_ID,
                },
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": GROK_TOKEN_UA,
                    "X-Grok-Client-Version": GROK_VERSION,
                },
                timeout=8,
            )
        except Exception as exc:
            last_error = f"请求异常: {exc}"
            logger.debug("token 轮询 %s", last_error)
            time.sleep(interval)
            continue

        payload = _json_body(response)
        error = str(payload.get("error") or "").strip()

        if 200 <= response.status_code < 300 and payload.get("access_token"):
            token = _normalize_token_payload(payload)
            if token is None:
                raise XaiOAuthError("token 响应缺少 access_token")
            logger.info(
                "已换取 token: access_token 长度 %d, refresh_token=%s, expires_in=%ss",
                len(str(token.get("access_token") or "")),
                "有" if token.get("refresh_token") else "无",
                token.get("expires_in"),
            )
            return token

        if error == "authorization_pending":
            last_error = error
        elif error == "slow_down":
            interval = min(interval + 5, 30)
            last_error = error
        elif error == "invalid_grant" and time.monotonic() < grace_deadline:
            # 授权刚提交时服务端可能还没落库，宽限期内按 pending 重试
            last_error = "invalid_grant(宽限期内重试)"
        elif error in ("expired_token", "access_denied", "invalid_grant"):
            desc = str(payload.get("error_description") or "").strip()
            raise XaiOAuthError(f"device token 终态失败: {error} {desc}".strip())
        else:
            last_error = f"HTTP {response.status_code} error={error or '未知'}"
            logger.debug("token 轮询 %s", last_error)

        time.sleep(interval)

    raise XaiOAuthError(f"device token 轮询超时: {last_error or '无响应'}")


def sso_to_token(sso: str, *, proxy: str = "", logger: logging.Logger | None = None) -> dict:
    """用 sso cookie 走 Device Flow 换出 OAuth token，失败抛 :class:`XaiOAuthError`。"""
    logger = logger or logging.getLogger(__name__)
    sso = str(sso or "").strip()
    if not sso:
        raise XaiOAuthError("sso 为空")

    principal_id = _sso_principal_id(sso)
    session = new_sso_session(sso, proxy=proxy)
    try:
        try:
            response = session.get("https://accounts.x.ai/", timeout=15)
        except Exception as exc:
            raise XaiOAuthError(f"校验 sso 网络异常: {exc}") from exc
        final_url = str(getattr(response, "url", "") or "")
        if response.status_code == 401 or "sign-in" in final_url or "sign-up" in final_url:
            raise XaiOAuthError("sso 无效（已被重定向到登录页）")
        logger.info(
            "sso 有效，principal_id=%s", f"{principal_id[:12]}..." if principal_id else "(空)"
        )

        device = request_device_code(session, logger=logger)
        open_url = device["open_url"]
        if _is_trusted_xai_url(open_url):
            try:
                session.get(open_url, timeout=15, allow_redirects=True)
            except Exception as exc:
                logger.debug("打开 verification URL 失败，继续 verify: %s", exc)

        verify_url = _verify_user_code(
            session, device["user_code"], open_url=open_url, logger=logger
        )
        if "/oauth2/device/done" not in verify_url.lower():
            _approve_user_code(
                session,
                device["user_code"],
                principal_id=principal_id,
                referer=verify_url or "https://accounts.x.ai/",
                logger=logger,
            )

        return poll_device_token(
            session, device["device_code"], interval=device["interval"], logger=logger
        )
    finally:
        try:
            session.close()
        except Exception as exc:
            logger.debug("关闭 sso session 失败: %s", exc)


def _verify_user_code(session, user_code: str, *, open_url: str, logger: logging.Logger) -> str:
    """提交 user_code，返回 verify 后的最终 URL。"""
    try:
        response = session.post(
            DEVICE_VERIFY_URL,
            data={"user_code": user_code},
            headers={**_FORM_HEADERS, "Referer": open_url or "https://accounts.x.ai/"},
            timeout=20,
            allow_redirects=True,
        )
    except Exception as exc:
        raise XaiOAuthError(f"device/verify 请求异常: {exc}") from exc

    verify_url = str(getattr(response, "url", "") or "")
    if response.status_code in (401, 403) or "sign-in" in verify_url or "sign-up" in verify_url:
        raise XaiOAuthError(f"device/verify 会话无效 HTTP {response.status_code}")
    if not 200 <= response.status_code < 400:
        raise XaiOAuthError(f"device/verify HTTP {response.status_code}")

    logger.info(
        "device/verify 完成%s", "（已直接授权）" if "/oauth2/device/done" in verify_url.lower() else ""
    )
    return verify_url


def _approve_user_code(
    session,
    user_code: str,
    *,
    principal_id: str,
    referer: str,
    logger: logging.Logger,
) -> None:
    """在 consent 页点「允许」。"""
    try:
        response = session.post(
            DEVICE_APPROVE_URL,
            data={
                "user_code": user_code,
                "action": "allow",
                "principal_type": "User",
                "principal_id": principal_id,
            },
            headers={**_FORM_HEADERS, "Referer": referer},
            timeout=20,
            allow_redirects=True,
        )
    except Exception as exc:
        raise XaiOAuthError(f"device/approve 请求异常: {exc}") from exc

    approve_url = str(getattr(response, "url", "") or "")
    if response.status_code in (401, 403) or "sign-in" in approve_url:
        raise XaiOAuthError(f"device/approve 被拒 HTTP {response.status_code}")
    if not 200 <= response.status_code < 400:
        raise XaiOAuthError(f"device/approve HTTP {response.status_code}")
    # 只认 URL / 明确的授权文案：consent 页的 JS bundle 与 i18n 字典里带有
    # 「设备已授权」等全站文案，单看 body 会误判成已授权而跳过真正的 approve。
    if not _device_authorized(approve_url, str(getattr(response, "text", "") or "")):
        raise XaiOAuthError(f"device/approve 未到达 done: {approve_url[:120]}")
    logger.info("device/approve 已允许")


__all__ = [
    "CLIENT_ID",
    "SCOPES",
    "XaiOAuthError",
    "decode_jwt_payload",
    "poll_device_token",
    "request_device_code",
    "sso_to_token",
]
