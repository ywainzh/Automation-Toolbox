"""Turnstile 浏览器的轻量网络策略与诊断。

这里只做两件事：

1. 通过 CDP 屏蔽注册页不需要的旗帜、统计和广告资源，给低连接数代理
   留出连接；
2. 记录 ``challenges.cloudflare.com`` 的加载状态，在组件未出现时给出
   可读的网络错误。

不拦截、不转发也不改写 Turnstile 请求，验证仍由浏览器正常加载并由用户
亲自完成。
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit, urlunsplit


NONESSENTIAL_URL_PATTERNS = (
    "*://flagcdn.com/*",
    "*://cdn.proxyscrape.com/img/flags/*",
    "*://eu.i.posthog.com/*",
    "*://eu-assets.i.posthog.com/*",
    "*://www.google-analytics.com/*",
    "*://region1.google-analytics.com/*",
    "*://www.googletagmanager.com/*",
    "*://pagead2.googlesyndication.com/*",
    "*://ad.doubleclick.net/*",
    "*://static.hotjar.com/*",
    "*://snap.licdn.com/*",
    "*://connect.facebook.net/*",
    "*://script.tapfiliate.com/*",
    "*://assets.apollo.io/*",
    "*://px.ads.linkedin.com/*",
    "*://api.iconify.design/*",
    "*://api.simplesvg.com/*",
    "*://api.unisvg.com/*",
    "*://www.google.com/*",
    "*://www.googleadservices.com/*",
    "*://accounts.google.com/*",
    "*://consent.cookiebot.com/*",
    "*://consentcdn.cookiebot.com/*",
    "*://js-eu1.hs-scripts.com/*",
    "*://api-eu1.hubapi.com/*",
    "*://forms-eu1.hscollectedforms.net/*",
    "*://n.proxyscrape.com/*",
    "*://widget.trustpilot.com/*",
    "*://static.cloudflareinsights.com/*",
    "*://aplo-evnt.com/*",
    "*://api.ipify.org/*",
    "*://ipapi.co/*",
    "*://api.proxyscrape.com/v4/check-ip-whitelist*",
    "*://api.proxyscrape.com/v4/countries-with-vat*",
)


def is_turnstile_url(url: str) -> bool:
    """判断 URL 是否属于 Cloudflare Turnstile challenge 域。"""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "challenges.cloudflare.com" or host.endswith(
        ".challenges.cloudflare.com"
    )


def safe_url(url: str) -> str:
    """移除 query/fragment，避免 challenge 参数进入日志。"""
    try:
        parsed = urlsplit(url)
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, "", "")
        )
    except ValueError:
        return "<invalid-url>"


def apply_nonessential_blocking(context, page, *, logger: logging.Logger):
    """用 CDP 屏蔽非必要资源；失败时降级为不屏蔽，不影响主流程。"""
    try:
        session = context.new_cdp_session(page)
        session.send("Network.enable")
        session.send(
            "Network.setBlockedURLs",
            {"urls": list(NONESSENTIAL_URL_PATTERNS)},
        )
        logger.info("已屏蔽非必要页面资源，保留注册页与 Turnstile 请求")
        return session
    except Exception as exc:
        logger.warning("设置浏览器资源精简策略失败，将继续正常加载: %s", exc)
        return None


class TurnstileNetworkMonitor:
    """收集 challenge 请求的最小状态，不保存响应体或敏感参数。"""

    def __init__(self) -> None:
        self.request_count = 0
        self.last_status: int | None = None
        self.last_target = ""
        self.last_failure = ""

    def attach(self, page) -> None:
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_request_failed)

    def summary(self) -> str:
        if self.last_failure:
            return (
                f"Turnstile 网络请求失败: {self.last_failure} "
                f"({self.last_target})"
            )
        if self.last_status is not None:
            return (
                f"Turnstile 最近响应 HTTP {self.last_status} "
                f"({self.last_target})，但组件未完成初始化"
            )
        if self.request_count:
            return "Turnstile 请求已发出，但在超时前没有收到响应"
        return "页面未发起 Turnstile 网络请求"

    def _on_request(self, request) -> None:
        if is_turnstile_url(request.url):
            self.request_count += 1
            self.last_target = safe_url(request.url)

    def _on_response(self, response) -> None:
        if is_turnstile_url(response.url):
            self.last_status = int(response.status)
            self.last_target = safe_url(response.url)

    def _on_request_failed(self, request) -> None:
        if not is_turnstile_url(request.url):
            return
        self.last_target = safe_url(request.url)
        failure = getattr(request, "failure", "")
        self.last_failure = str(failure or "unknown network error")[:200]


__all__ = [
    "NONESSENTIAL_URL_PATTERNS",
    "TurnstileNetworkMonitor",
    "apply_nonessential_blocking",
    "is_turnstile_url",
    "safe_url",
]
