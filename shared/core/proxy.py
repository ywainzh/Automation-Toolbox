"""默认本地代理解析：把配置里的 ``proxy`` 值解析为 curl_cffi 的 ``proxies`` 参数。

优先级（从高到低）：
1. 调用方显式传入的 ``proxy`` 配置（config.yaml 顶层 ``proxy``）；
2. 环境变量 ``HTTPS_PROXY`` / ``HTTP_PROXY``（curl_cffi 也会读，这里显式取出便于日志）；
3. 以上都没有返回 ``None``，表示直连。

本模块不接触节点池（core/proxy_pool.py 单独负责带认证的上游代理）；它只
负责把「本机默认代理」统一成一个可传给 curl_cffi Session 的 ``proxies`` dict。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# 粘性会话网关的占位符，写在代理用户名里，例如
# ``http://Default.{session}:pw@gateway:2260``
PROXY_SESSION_PLACEHOLDER = "{session}"


def resolve_proxies(proxy: str = "") -> dict[str, str] | None:
    """把配置值解析为 curl_cffi 的 ``proxies`` dict。

    - 传入 ``proxy`` 为 ``http://127.0.0.1:7897`` 时，返回
      ``{"http": ..., "https": ...}``；
    - 为空时回落环境变量 ``HTTPS_PROXY`` / ``HTTP_PROXY``；
    - 都没有返回 ``None``（直连）。
    """
    value = str(proxy or "").strip()
    if value:
        if "://" not in value:
            value = "http://" + value
        return {"http": value, "https": value}

    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        env = os.environ.get(key, "").strip()
        if env:
            logger.debug("使用环境变量 %s 作为默认代理: %s", key, _safe_proxy(env))
            if "://" not in env:
                env = "http://" + env
            return {"http": env, "https": env}

    return None


def _safe_proxy(url: str) -> str:
    """日志安全的代理地址：去掉用户名密码。"""
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(url)
        return urlunsplit((parts.scheme, f"{parts.hostname}:{parts.port or ''}", "", "", ""))
    except ValueError:
        return "<invalid-proxy>"


def apply_proxies(session: Any, proxies: dict[str, str] | None) -> None:
    """把 ``proxies`` dict 设置到已构造的 curl_cffi Session 上。

    仅当传入的 proxy 非空时才改动 session；None 表示保持直连
    （session 本身默认不代理）。
    """
    if proxies:
        session.proxies = proxies


def proxy_server_url(proxy: str = "") -> str:
    """返回浏览器 ``--proxy-server`` 可用的代理地址。

    - 传入 ``proxy`` 为 ``http://127.0.0.1:7897`` 时原样返回；
    - 空时回落环境变量 ``HTTPS_PROXY`` / ``HTTP_PROXY``；
    - 都没有返回空串（浏览器直连）。
    """
    value = str(proxy or "").strip()
    if value:
        if "://" not in value:
            value = "http://" + value
        return value
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        env = os.environ.get(key, "").strip()
        if env:
            if "://" not in env:
                env = "http://" + env
            return env
    return ""


def safe_proxy_label(proxy: str = "") -> str:
    """把代理地址裁成可入日志的 ``scheme://host:port``，丢掉账号密码。

    代理串常带 ``user:pass@``，直接打印等于把凭据写进日志文件。
    """
    value = proxy_server_url(proxy)
    if not value:
        return ""
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if not host:
        return "<invalid-proxy>"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme or 'http'}://{host}{port}"


def proxy_has_session_slot(proxy: str = "") -> bool:
    """代理串是否带 ``{session}`` 占位符。

    带占位符即声明这是一个粘性会话网关：同一 session 名固定一个出口 IP，
    不同 session 名分到不同 IP。因此单个 URL 能充当多个互相独立的出口，
    多任务并发注册不必再降级为串行。
    """
    return PROXY_SESSION_PLACEHOLDER in str(proxy or "")


def render_proxy_session(proxy: str = "", session: str = "") -> str:
    """把代理串里的 ``{session}`` 替换成本次会话名。

    必须在任何 URL 解析之前调用：占位符残留会被原样当作用户名的一部分
    发给网关，认证直接失败。session 名过滤为 ``[A-Za-z0-9_-]``，避免
    ``:`` / ``@`` 之类字符破坏 URL 结构。
    """
    value = str(proxy or "")
    if not proxy_has_session_slot(value):
        return value.strip()
    name = re.sub(r"[^A-Za-z0-9_-]", "", str(session or "")) or "default"
    return value.replace(PROXY_SESSION_PLACEHOLDER, name).strip()


__all__ = [
    "resolve_proxies",
    "apply_proxies",
    "proxy_server_url",
    "safe_proxy_label",
    "PROXY_SESSION_PLACEHOLDER",
    "proxy_has_session_slot",
    "render_proxy_session",
]