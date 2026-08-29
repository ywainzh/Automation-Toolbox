"""基于 DrissionPage + 系统 Chrome 的 Turnstile provider。

默认自动定位 Turnstile 复选框并模拟点击（移植自 Cloudflyer 的 Shadow DOM
穿透逻辑），在无法自动通过时降级为等待用户人工验证。带认证的上游代理
通过 :mod:`core.proxy_bridge` 转为回环代理；HTTPS 保持端到端加密，不使用
Cloudflyer 的 MITM、DNS 改写或合成页面逻辑。
"""

from __future__ import annotations

import logging
import os
import random
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from shared.browser.human_input import DrissionBackend, HumanInput
from shared.core.exit_check import (
    BLOCKED_ASN_NUMS,
    BLOCKED_ISP_SUBSTR,
    format_exit,
)
from shared.core.proxy import proxy_server_url
from shared.core.proxy_bridge import AuthenticatedProxyBridge
from shared.core.proxy_pool import ProxyPool
from shared.models.credential import ProxyCredential
from shared.providers.base import TurnstileProvider
from apps.proxyscrape.providers.turnstile.network import NONESSENTIAL_URL_PATTERNS, safe_url


SIGN_UP_URL = "https://dashboard.proxyscrape.com/v2/sign-up"
_TOKEN_SELECTOR = 'input[name="cf-turnstile-response"]'
_POLL_INTERVAL = 0.2
_BROWSER_RUN_LOCK = threading.Lock()

# Turnstile 复选框在 iframe 内的标准位置：左侧 24px、垂直居中
# （新版 Turnstile iframe 内无 checkbox DOM，交互区是 canvas/overlay）
_TS_CLICK_OFFSET_X = 24.0


class DrissionTurnstileLoadError(RuntimeError):
    """页面或 Turnstile 网络加载失败，可串行换代理重试。"""


class ManualDrissionTurnstileProvider(TurnstileProvider):
    """使用普通 Chrome 及原生指纹完成 Turnstile 验证。

    默认自动定位复选框并点击（Cloudflyer 方式）；自动点击失败时可观察
    窗口由用户补点。Chrome 版本会校验，低于门槛值直接报错。
    """

    def __init__(
        self,
        *,
        sign_up_url: str = SIGN_UP_URL,
        timeout: float = 150.0,
        window_size: str = "1280,900",
        browser_path: str,
        minimum_browser_major: int = 150,
        block_nonessential: bool = True,
        auto_click: bool = True,
        click_interval: float = 2.0,
        proxy_attempts: int = 3,
        proxy_pool: ProxyPool | None = None,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.sign_up_url = str(sign_up_url or "").strip()
        if not self.sign_up_url:
            raise ValueError("Turnstile 页面地址不能为空")
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("Turnstile 等待超时必须大于 0 秒")
        self.window_width, self.window_height = self._parse_window_size(
            window_size
        )
        self.browser_path = self._resolve_browser_path(browser_path)
        self.minimum_browser_major = int(minimum_browser_major)
        if self.minimum_browser_major <= 0:
            raise ValueError("minimum_browser_major 必须大于 0")
        self.block_nonessential = bool(block_nonessential)
        self.auto_click = bool(auto_click)
        self.click_interval = float(click_interval)
        if self.click_interval <= 0:
            raise ValueError("Turnstile 自动点击间隔必须大于 0 秒")
        self.proxy_attempts = int(proxy_attempts)
        if self.proxy_attempts <= 0:
            raise ValueError("Turnstile 代理尝试次数必须大于 0")
        self.proxy_pool = proxy_pool
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)

        self._page: Any | None = None
        self._bridge: AuthenticatedProxyBridge | None = None
        self._profile_temp: tempfile.TemporaryDirectory | None = None
        self._current_proxy: ProxyCredential | None = None
        self._human: HumanInput | None = None
        self._exit_cache: tuple[str, dict] | None = None

    @property
    def current_proxy(self) -> ProxyCredential | None:
        return self._current_proxy

    def get_token(self, *, email: str = "", password: str = "") -> str:
        if bool(email) != bool(password):
            raise ValueError("预填注册表单时 email 和 password 必须同时提供")
        with _BROWSER_RUN_LOCK:
            return self._get_token_serial(email=email, password=password)

    def _get_token_serial(self, *, email: str, password: str) -> str:
        last_error: Exception | None = None
        attempts = self.proxy_attempts if self.proxy_pool is not None else 1
        for attempt in range(1, attempts + 1):
            self.close()
            self._current_proxy = None
            try:
                # 出口 IP 信誉预检：命中黑名单直接换代理（计入失败重试）
                if (
                    self.proxy_pool is not None
                    and self._current_proxy is not None
                ):
                    blocked, reason = self.check_exit_reputation()
                    self.logger.info("%s", reason)
                    if blocked:
                        raise DrissionTurnstileLoadError(reason)
                page = self._open_browser()
                self._prepare_network(page)
                self._navigate_and_preconnect(page)
                token = self._wait_for_token_and_fill_form(
                    page,
                    email=email,
                    password=password,
                )
                if self.proxy_pool is not None and self._current_proxy is not None:
                    self.proxy_pool.report_success(self._current_proxy)
                self.logger.info("已获取 Turnstile token（%d 字符）", len(token))
                return token
            except DrissionTurnstileLoadError as exc:
                last_error = exc
                self._report_failure(exc)
                if attempt >= attempts:
                    raise
                self.logger.warning(
                    "Turnstile 网络加载失败，关闭 Chrome 并串行切换代理 "
                    "(%d/%d): %s",
                    attempt,
                    attempts,
                    exc,
                )
            except Exception as exc:
                self._report_failure(exc)
                raise
            finally:
                self.close()
        raise RuntimeError(f"Turnstile 代理尝试异常结束: {last_error}")

    def close(self) -> None:
        page, bridge, profile_temp = (
            self._page,
            self._bridge,
            self._profile_temp,
        )
        self._page = None
        self._bridge = None
        self._profile_temp = None
        self._human = None  # 一并丢弃虚拟鼠标位置
        if page is not None:
            try:
                page.quit(timeout=5, force=True)
            except Exception:
                self.logger.debug("关闭 DrissionPage Chrome 失败", exc_info=True)
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                self.logger.debug("关闭本地代理认证桥失败", exc_info=True)
        if profile_temp is not None:
            try:
                profile_temp.cleanup()
            except Exception:
                self.logger.debug("清理 Chrome 临时配置目录失败", exc_info=True)

    def _open_browser(self):
        try:
            from DrissionPage import ChromiumOptions, ChromiumPage
        except ImportError as exc:
            raise RuntimeError(
                "未安装 DrissionPage，请执行 `pip install -r requirements.txt`"
            ) from exc

        if self.proxy_pool is not None:
            self.proxy_pool.ensure_valid()
            self._current_proxy = self.proxy_pool.acquire()
            self._bridge = AuthenticatedProxyBridge(
                self._current_proxy,
                logger=self.logger,
            ).start()
        self._profile_temp = tempfile.TemporaryDirectory(
            prefix="proxyscrape-chrome-profile-"
        )

        options = ChromiumOptions().auto_port(tmp_path=self._profile_temp.name)
        options.set_paths(browser_path=self.browser_path)
        if self._bridge is not None:
            options.set_proxy(self._bridge.url)
        else:
            server_url = proxy_server_url(self.proxy)
            if server_url:
                options.set_proxy(server_url)
                self.logger.info("Turnstile Chrome 经默认代理 %s", server_url)
        options.set_argument(
            "--window-size",
            f"{self.window_width},{self.window_height}",
        )
        options.set_argument("--no-first-run")
        options.set_argument("--no-default-browser-check")
        options.set_argument("--disable-background-networking")
        options.set_argument("--disable-component-update")
        options.set_argument("--disable-sync")
        # 防 WebRTC 泄漏真实 IP（借鉴 grok-register-panel 的 block_webrtc）
        options.set_argument(
            "--enforce-webrtc-ip-permission-check"
        )
        options.set_pref("translate.enabled", False)
        options.set_load_mode("eager")
        options.set_timeouts(
            base=0.5,
            page_load=min(60.0, self.timeout),
            script=10,
        )

        try:
            self._page = ChromiumPage(options, timeout=0.5)
            self._human = HumanInput(
                DrissionBackend(self._page), logger=self.logger
            )
            user_agent = str(
                self._page.run_js("return navigator.userAgent;") or ""
            )
        except Exception as exc:
            raise RuntimeError(f"启动 Chrome/DrissionPage 失败: {exc}") from exc

        # 时区/语言与出口 IP 地理位置对齐（CF 会比对 IP 与浏览器时区）
        self._align_locale_to_exit_ip(self._page)

        match = re.search(r"\bChrome/(\d+)", user_agent)
        major = int(match.group(1)) if match else 0
        if major < self.minimum_browser_major:
            raise RuntimeError(
                f"Chrome 版本过低或无法识别: {major or 'unknown'}；"
                f"要求至少 {self.minimum_browser_major}，不会使用 Chromium 141"
            )
        if self.proxy_pool is not None and self._current_proxy is not None:
            self.logger.info(
                "使用系统 Chrome %d + DrissionPage，经代理池 %s",
                major,
                self.proxy_pool.safe_label(self._current_proxy),
            )
        else:
            # 没有代理池不等于直连：设置页的固定代理走的是另一条路径，
            # 这里必须按实际生效的出口报，否则读日志会误判代理没起作用。
            self.logger.info(
                "使用系统 Chrome %d + DrissionPage，%s",
                major,
                "经固定代理" if self._effective_proxy_url() else "本机直连",
            )
        self._log_exit_ip()
        return self._page

    def _log_exit_ip(self) -> None:
        """打印实际出口 IP 与归属地区。

        代理地址可能带账号密码，只打印探测到的出口，不打印代理本身。
        """
        info = self._exit_ip_info()
        ip = str(info.get("ip") or "")
        if not ip:
            self.logger.warning("出口 IP 探测失败，无法确认代理是否生效")
            return
        via = "代理" if self._effective_proxy_url() else "直连"
        self.logger.info("%s出口: %s", via, format_exit(ip, info))

    # ---- 出口 IP 信誉与时区对齐（借鉴 grok-register-panel）----

    def _align_locale_to_exit_ip(self, page) -> None:
        """让浏览器时区/语言与代理出口 IP 地理位置对齐。

        CF 会比对 IP 归属地与浏览器时区/语言；不一致是强风控信号。
        通过 CDP Emulation.setTimezoneOverride 与覆盖 navigator.language
        实现；探测失败时静默跳过，不影响流程。
        """
        info = self._exit_ip_info()
        if not info:
            return
        tz = str(info.get("timezone") or "")
        country = str(info.get("country_code") or "").lower()
        try:
            if tz:
                page.run_cdp("Emulation.setTimezoneOverride", timezoneId=tz)
            if country and len(country) == 2:
                page.run_cdp(
                    "Page.addScriptToEvaluateOnNewDocument",
                    source=(
                        "Object.defineProperty(navigator,'language',"
                        "{get:()=>'%s'});"
                        "Object.defineProperty(navigator,'languages',"
                        "{get:()=>['%s']});" % (country, country)
                    ),
                )
            if tz:
                self.logger.info("已按出口 IP 对齐时区: %s", tz)
        except Exception as exc:
            self.logger.debug("时区/语言对齐失败（忽略）: %s", exc)

    def _effective_proxy_url(self) -> str:
        """当前真正生效的代理地址：认证桥 > 固定代理 > 环境变量。

        探测出口时必须走这条链路，否则设置页配的 ``common.proxy``（不进环境
        变量）会被漏掉，探到的是本机出口，日志反而误导。
        """
        if self._bridge is not None:
            return self._bridge.url
        return proxy_server_url(self.proxy) or proxy_server_url(
            os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or ""
        )

    def _exit_ip_info(self) -> dict:
        """经当前生效代理探测出口 IP 并查归属地信息；失败返回空 dict。

        结果按代理地址缓存：一次会话内出口不会变，而时区对齐、信誉检查、
        日志三处都要用，重复探测等于白等两次跨境往返。换代理重试时代理地址
        随之改变，缓存自然失效。
        """
        import json
        import urllib.request

        proxy_url = self._effective_proxy_url()
        if self._exit_cache is not None and self._exit_cache[0] == proxy_url:
            return self._exit_cache[1]
        handlers = []
        if proxy_url:
            handlers.append(
                urllib.request.ProxyHandler(
                    {"http": proxy_url, "https": proxy_url}
                )
            )
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        for url in (
            "https://ipwho.is/",       # 返回自带 timezone/country_code
            "https://ipapi.co/json/",
        ):
            try:
                raw = opener.open(url, timeout=8).read().decode(
                    "utf-8", errors="replace"
                )
                data = json.loads(raw or "{}")
                if data.get("success") is False or not data.get("ip"):
                    continue
                info = {
                    "ip": data.get("ip"),
                    "timezone": data.get("timezone") or "",
                    "country_code": data.get("country_code")
                    or data.get("countryCode")
                    or "",
                    "asn": data.get("connection", {}).get("asn"),
                    "isp": str(
                        data.get("connection", {}).get("isp")
                        or data.get("org")
                        or ""
                    ).lower(),
                    "city": data.get("city") or "",
                    "country": data.get("country") or "",
                }
                self._exit_cache = (proxy_url, info)
                return info
            except Exception:
                continue
        return {}

    def check_exit_reputation(self) -> tuple[bool, str]:
        """检查出口 IP 是否命中 ASN/ISP 黑名单，返回 (是否命中, 描述)。"""
        info = self._exit_ip_info()
        if not info:
            return False, "出口 IP 探测失败（跳过黑名单检查）"
        asn = info.get("asn")
        try:
            asn = int(asn)
        except (TypeError, ValueError):
            asn = None
        blob = f"{info.get('isp', '')} {info.get('city', '')}".lower()
        if asn in BLOCKED_ASN_NUMS:
            return True, f"出口 IP 命中黑名单 ASN{asn}: {blob}"
        for key in BLOCKED_ISP_SUBSTR:
            if key in blob:
                return True, f"出口 IP 命中黑名单 ISP '{key}': {blob}"
        return False, f"出口 IP 信誉检查通过: {blob or info.get('ip', '?')}"

    def _prepare_network(self, page) -> None:
        if self.block_nonessential:
            page.run_cdp("Network.enable")
            page.run_cdp(
                "Network.setBlockedURLs",
                urls=list(NONESSENTIAL_URL_PATTERNS),
            )
            self.logger.info(
                "已精简非必要资源，保留主页面与 Cloudflare 官方请求"
            )
        page.listen.start(
            targets="challenges.cloudflare.com",
            method=True,
            res_type=True,
        )

    def _navigate_and_preconnect(self, page) -> None:
        if self.proxy_pool is not None:
            self.proxy_pool.ensure_valid()
        try:
            loaded = page.get(
                self.sign_up_url,
                timeout=min(60.0, self.timeout),
            )
        except Exception as exc:
            raise DrissionTurnstileLoadError(
                f"注册页加载失败: {exc}"
            ) from exc
        if not loaded:
            raise DrissionTurnstileLoadError("注册页加载失败（Chrome 返回 false）")

        # Cloudflare 官方建议尽早对 challenges.cloudflare.com 建立连接。
        try:
            page.run_js(
                """const existing = document.querySelector(
                    'link[rel="preconnect"][href="https://challenges.cloudflare.com"]'
                );
                if (!existing) {
                    const link = document.createElement('link');
                    link.rel = 'preconnect';
                    link.href = 'https://challenges.cloudflare.com';
                    link.crossOrigin = 'anonymous';
                    document.head.prepend(link);
                }"""
            )
        except Exception as exc:
            raise DrissionTurnstileLoadError(
                f"添加 Cloudflare preconnect 失败: {exc}"
            ) from exc

    def _wait_for_token_and_fill_form(
        self,
        page,
        *,
        email: str,
        password: str,
    ) -> str:
        deadline = time.monotonic() + self.timeout
        form_filled = not email
        widget_ready = False
        last_network = "尚未收到 Turnstile 网络响应"
        auto_clicked_at = 0.0  # 最近一次自动点击的时刻（monotonic）
        auto_click_attempts = 0
        auto_click_success = False

        while time.monotonic() < deadline:
            if self.proxy_pool is not None:
                self.proxy_pool.ensure_valid()
            packet = page.listen.wait(
                count=1,
                timeout=0.02,
                fit_count=False,
            )
            packets = packet if isinstance(packet, list) else [packet]
            for item in (value for value in packets if value):
                last_network = self._inspect_packet(item)

            if not form_filled:
                try:
                    email_input = page.ele('css:input[type="email"]', timeout=0.1)
                    password_inputs = page.eles(
                        'css:input[type="password"]',
                        timeout=0.1,
                    )
                    if email_input and len(password_inputs) >= 2:
                        human = self._require_human()
                        # 页面就绪后的"阅读表单"停顿
                        human.pause(0.5, 1.4)
                        # 模拟人工：拟人化点击聚焦 -> 逐字符输入 -> 字段间随机停顿
                        human.type_text(email_input, email)
                        human.pause(0.4, 1.0)
                        human.type_text(password_inputs[0], password)
                        human.pause(0.4, 1.0)
                        human.type_text(password_inputs[1], password)
                        form_filled = True
                        self.logger.info(
                            "已模拟人工逐字输入注册邮箱和两次密码（密码不写入日志）"
                        )
                except Exception as exc:
                    self.logger.debug("注册表单尚未可填写: %s", exc)

            try:
                state = page.run_js(
                    """const token = document.querySelector(
                        'input[name="cf-turnstile-response"]'
                    );
                    return {
                        turnstileReady: typeof window.turnstile === 'object',
                        tokenPresent: Boolean(token),
                        token: token ? String(token.value || '') : ''
                    };"""
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Chrome 页面连接已断开，人工验证未完成: {exc}"
                ) from exc

            token = str((state or {}).get("token", "")).strip()
            if token:
                return token
            if (
                not widget_ready
                and (state or {}).get("turnstileReady")
                and (state or {}).get("tokenPresent")
            ):
                widget_ready = True
                if self.auto_click:
                    self.logger.info(
                        "Turnstile 已初始化，尝试自动勾选“我是人类”"
                    )
                else:
                    self.logger.info(
                        "Turnstile 已初始化，请在 Chrome 窗口中亲自完成验证"
                    )

            # 自动点击复选框（仅在组件就绪且没有 token 时周期尝试）
            if (
                self.auto_click
                and widget_ready
                and time.monotonic() - auto_clicked_at >= self.click_interval
            ):
                auto_clicked_at = time.monotonic()
                auto_click_attempts += 1
                try:
                    auto_click_success = self._click_turnstile_checkbox(page)
                    if auto_click_success:
                        self.logger.debug(
                            "已自动点击 Turnstile 复选框（第 %d 次）",
                            auto_click_attempts,
                        )
                except Exception as exc:
                    self.logger.debug(
                        "自动点击 Turnstile 复选框失败: %s", exc
                    )

            time.sleep(_POLL_INTERVAL)

        if not widget_ready:
            raise DrissionTurnstileLoadError(
                f"Turnstile 在 {self.timeout:.0f}s 内未完成初始化；"
                f"{last_network}"
            )
        hint = (
            "已自动尝试点击多次但未生成 token，请检查窗口是否被拦截"
            if auto_click_success
            else "请确认验证框已显示且已由本人完成"
        )
        raise TimeoutError(
            f"等待 Turnstile 验证超时（{self.timeout:.0f}s，自动点击 "
            f"{auto_click_attempts} 次）。{hint}。"
        )

    def _require_human(self) -> HumanInput:
        if self._human is None:
            raise RuntimeError("浏览器尚未启动，拟人化输入不可用")
        return self._human

    def _click_turnstile_checkbox(self, page) -> bool:
        """拟人化点击 Turnstile 复选框（多策略，借鉴 grok-register-panel）。

        策略 0（首选）：Shadow DOM 穿透定位复选框 -> 取视口坐标 ->
        贝塞尔移动 + 按下/抬起分离（保留原 Cloudflyer 路径）。

        策略 1（新增）：新版 Turnstile iframe 内无 checkbox DOM 元素
        （canvas/overlay 渲染），穿透会找不到目标。改为：取 iframe 元素
        的 bounding box，点击其**左侧 24px、垂直居中**的标准位置。

        策略 2（兗底）：穿透找到元素但 CDP 点击失败时退回原生 click()。
        """
        # ---- 策略 0：Shadow DOM 穿透 + 贝塞尔点击 ----
        try:
            button = self._locate_cf_button(page)
            if button is not None:
                clicked = False
                try:
                    mx, my = button.rect.viewport_midpoint
                    tx = int(mx + random.uniform(-2.5, 2.5))
                    ty = int(my + random.uniform(-2.0, 2.0))
                    clicked = self._require_human().click_point(tx, ty)
                except Exception:
                    pass
                if not clicked:
                    button.click()  # 策略 2 兜底
                return True
        except Exception:
            pass

        # ---- 策略 1：iframe bounding box + 左侧 24px 坐标点击 ----
        return self._click_turnstile_iframe_offset(page)

    def _click_turnstile_iframe_offset(self, page) -> bool:
        """按 Turnstile iframe 外框坐标点击复选框标准位置。

        checkbox 位于 iframe 左侧 24px、垂直居中处；在中心附近加小幅
        随机偏移后走贝塞尔轨迹。找不到 iframe 或坐标异常返回 False。
        """
        try:
            iframe_ele = page.ele(
                'css:iframe[src*="challenges.cloudflare.com"]',
                timeout=0.5,
            )
            if iframe_ele is None:
                return False
            rect = iframe_ele.run_js(
                "return {x: this.getBoundingClientRect().x,"
                "y: this.getBoundingClientRect().y,"
                "w: this.getBoundingClientRect().width,"
                "h: this.getBoundingClientRect().height};"
            ) or {}
            w = float(rect.get("w") or 0)
            h = float(rect.get("h") or 0)
            if w <= 0 or h <= 0:
                return False
            tx = int(
                float(rect["x"]) + _TS_CLICK_OFFSET_X
                + random.uniform(-2.0, 2.0)
            )
            ty = int(float(rect["y"]) + h / 2 + random.uniform(-2.0, 2.0))
            if not self._require_human().click_point(tx, ty):
                return False
            self.logger.debug(
                "已按 iframe 坐标点击 Turnstile (%d, %d)" % (tx, ty)
            )
            return True
        except Exception as exc:
            self.logger.debug("iframe 坐标点击 Turnstile 失败: %s", exc)
            return False

    @staticmethod
    def _locate_cf_button(page):
        """按 Cloudflyer 逻辑寻找 Turnstile 复选框。

        DOM 结构：隐藏 ``input[name*=turnstile]`` 的父级是带 shadow root 的
        容器；其 shadow root 子元素是 Turnstile iframe；iframe 内 body 的
        shadow root 里是可点击的 checkbox。
        """
        try:
            eles = page.eles("tag:input")
        except Exception:
            return None
        for ele in eles:
            try:
                attrs = ele.attrs or {}
            except Exception:
                continue
            if "name" not in attrs or "type" not in attrs:
                continue
            if "turnstile" in str(attrs["name"]) and attrs["type"] == "hidden":
                parent = ele.parent()
                shadow_root = parent.shadow_root if parent is not None else None
                if shadow_root is None:
                    continue
                iframe = shadow_root.child()
                if iframe is None:
                    continue
                try:
                    body = iframe("tag:body")
                except Exception:
                    continue
                if body is None:
                    continue
                try:
                    return body.shadow_root("tag:input")
                except Exception:
                    continue
        return None

    @staticmethod
    def _inspect_packet(packet) -> str:
        target = safe_url(packet.url)
        parsed = urlsplit(packet.url)
        if packet.is_failed:
            error = str(getattr(packet.fail_info, "errorText", "") or "unknown")
            # Cloudflare 文档说明某些随机子域 DNS 失败是非致命现象。
            if parsed.hostname != "challenges.cloudflare.com":
                return f"非致命 challenge 子域失败: {error} ({target})"
            if error in {"net::ERR_ABORTED", "net::ERR_CONNECTION_ABORTED"}:
                return f"challenge 跳转连接已切换: {error} ({target})"
            raise DrissionTurnstileLoadError(
                f"Cloudflare 请求失败: {error} ({target})"
            )

        status = int(getattr(packet.response, "status", 0) or 0)
        path = parsed.path.lower()
        if status >= 400 and not (status == 401 and "/pat/" in path):
            raise DrissionTurnstileLoadError(
                f"Cloudflare 请求返回 HTTP {status} ({target})"
            )
        return f"Cloudflare 最近响应 HTTP {status} ({target})"

    def _report_failure(self, exc: Exception) -> None:
        if self.proxy_pool is not None and self._current_proxy is not None:
            self.proxy_pool.report_failure(
                self._current_proxy,
                reason=str(exc),
            )

    @staticmethod
    def _parse_window_size(value: str) -> tuple[int, int]:
        match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", str(value or ""))
        if not match:
            raise ValueError("浏览器窗口尺寸必须使用 `宽,高` 格式")
        width, height = int(match.group(1)), int(match.group(2))
        if width < 320 or height < 240:
            raise ValueError("浏览器窗口尺寸不能小于 320,240")
        return width, height

    @staticmethod
    def _resolve_browser_path(value: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            raise ValueError("Drission provider 必须配置系统 Chrome browser_path")
        path = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"系统 Chrome 不存在: {path}")
        return str(path)


__all__ = [
    "DrissionTurnstileLoadError",
    "ManualDrissionTurnstileProvider",
]
