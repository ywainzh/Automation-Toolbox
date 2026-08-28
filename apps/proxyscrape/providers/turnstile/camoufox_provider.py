"""基于 Camoufox（反检测 Firefox）+ Playwright 的 Turnstile provider。

移植自 grok-register-panel 的过盾方案（该项目长期稳定通过 CF 验证）：
- ``humanize=True``：Camoufox 内置人类化鼠标移动（贝塞尔轨迹）；
- ``geoip=<出口IP>``：时区/语言/经纬度与代理出口 IP 对齐；
- ``block_webrtc=True``：防 WebRTC 泄漏真实 IP；
- headed 模式：headless 指纹易被识别，且 Windows 下 headless 易崩；
- 不传 ``ff_version``：版本号与引擎不匹配时 Turnstile 会拒绝通过；
- 出口 IP 预解析 + 黑名单检查：命中直接换代理重试。

Turnstile 点击采用坐标点击（iframe 左侧 24px 垂直居中）：新版 Turnstile
iframe 内无 checkbox DOM 元素（canvas/overlay 渲染），DOM 点击不可靠。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from urllib.parse import urlparse

from shared.core.proxy import proxy_server_url
from shared.providers.base import TurnstileProvider


SIGN_UP_URL = "https://dashboard.proxyscrape.com/v2/sign-up"
_TOKEN_JS = """(() => {
  const byInput = String((document.querySelector(
      'input[name="cf-turnstile-response"]') || {}).value || '').trim();
  if (byInput) return byInput;
  try {
    if (window.turnstile && typeof turnstile.getResponse === 'function') {
      return String(turnstile.getResponse() || '').trim();
    }
  } catch(e) {}
  return '';
})()"""
_MIN_TOKEN_LEN = 80
# 出口 IP 黑名单（与 drission 引擎一致；CF 对这些 ISP 风控极严）
_BLOCKED_ASN_NUMS = {5650, 7922}          # Frontier / Comcast
_BLOCKED_ISP_SUBSTR = (
    "comcast cable",
    "comcast ip services",
    "frontier communications",
)


class CamoufoxTurnstileLoadError(RuntimeError):
    """页面或 Turnstile 加载失败（代理问题），可串行换代理重试。"""


def _build_camoufox_proxy(proxy_str: str) -> dict:
    """把代理 URL 转换为 Playwright proxy dict（照搬 grok-register-panel）。"""
    proxy_str = (proxy_str or "").strip()
    if not proxy_str:
        return {}
    parsed = urlparse(proxy_str)
    if parsed.scheme and parsed.hostname:
        server = f"{parsed.scheme}://{parsed.hostname}"
        if parsed.port:
            server += f":{parsed.port}"
    else:
        server = proxy_str
    result: dict = {"server": server}
    if parsed.username:
        result["username"] = parsed.username
    if parsed.password:
        result["password"] = parsed.password
    return result


def _resolve_exit_ip(proxy_url: str, timeout: float = 8.0) -> str:
    """经代理多源探测出口公网 IP（供 geoip 使用）；失败返回空串。"""
    import urllib.request

    proxy_str = (proxy_url or "").strip()
    handler = (
        urllib.request.ProxyHandler({"http": proxy_str, "https": proxy_str})
        if proxy_str
        else urllib.request.ProxyHandler({})
    )
    opener = urllib.request.build_opener(handler)
    deadline = time.monotonic() + max(2.0, min(timeout, 20.0))
    for url in (
        "https://api.ipify.org",
        "https://checkip.amazonaws.com",
        "https://icanhazip.com",
    ):
        try:
            raw = opener.open(url, timeout=6).read().decode("utf-8", "replace")
            ip = raw.strip()
            if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
                return ip
        except Exception:
            if time.monotonic() > deadline:
                break
    return ""


def lookup_exit_meta(ip: str) -> dict:
    """查出口 IP 归属（ASN/ISP），强制直连；失败返回空 dict。"""
    import json
    import urllib.request

    ip = (ip or "").strip()
    if not ip:
        return {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        raw = opener.open(f"https://ipwho.is/{ip}", timeout=10).read().decode(
            "utf-8", errors="replace"
        )
        data = json.loads(raw or "{}")
        conn = data.get("connection") or {}
        return {
            "asn": conn.get("asn"),
            "isp": str(conn.get("isp") or data.get("isp") or "").lower(),
            "city": data.get("city") or "",
            "timezone": data.get("timezone") or "",
        }
    except Exception:
        return {}


def is_blocked_exit(ip: str) -> tuple[bool, str]:
    """出口 IP 是否命中黑名单，返回 (是否命中, 描述)。"""
    info = lookup_exit_meta(ip)
    if not info:
        return False, "出口 IP 归属查询失败（跳过黑名单检查）"
    try:
        asn = int(info.get("asn"))
    except (TypeError, ValueError):
        asn = None
    blob = f"{info.get('isp', '')} {info.get('city', '')}".lower()
    if asn in _BLOCKED_ASN_NUMS:
        return True, f"命中黑名单 ASN{asn}: {blob}"
    for key in _BLOCKED_ISP_SUBSTR:
        if key in blob:
            return True, f"命中黑名单 ISP '{key}': {blob}"
    return False, f"出口信誉检查通过: {blob or ip}"


class ManualCamoufoxTurnstileProvider(TurnstileProvider):
    """使用 Camoufox（伪装成普通用户指纹的 Firefox）完成 Turnstile 验证。"""

    def __init__(
        self,
        *,
        sign_up_url: str = SIGN_UP_URL,
        timeout: float = 150.0,
        window_size: str = "1280,900",
        headless: bool = False,
        block_nonessential: bool = True,
        auto_click: bool = True,
        click_interval: float = 2.0,
        proxy_attempts: int = 3,
        proxy_pool=None,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.sign_up_url = str(sign_up_url or "").strip()
        if not self.sign_up_url:
            raise ValueError("Turnstile 页面地址不能为空")
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("Turnstile 等待超时必须大于 0 秒")
        match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", str(window_size or ""))
        if not match:
            raise ValueError("浏览器窗口尺寸必须使用 `宽,高` 格式")
        self.window_width, self.window_height = int(match.group(1)), int(
            match.group(2)
        )
        self.headless = bool(headless)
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
        self._exit_ip: str = ""
        self._bridge = None
        self._current_proxy = None

    # ---- 生命周期 ----

    def get_token(self, *, email: str = "", password: str = "") -> str:
        """获取 Turnstile token；代理池场景下串行换代理重试。

        Camoufox 启动较慢（约 5~15s），每次尝试新建独立实例，
        结束后彻底关闭，避免进程残留。
        """
        last_error: Exception | None = None
        attempts = self.proxy_attempts if self.proxy_pool is not None else 1
        self._current_proxy = None
        for attempt in range(1, attempts + 1):
            try:
                token = self._get_token_once(email=email, password=password)
                if self.proxy_pool is not None and self._current_proxy is not None:
                    self.proxy_pool.report_success(self._current_proxy)
                self.logger.info("已获取 Turnstile token（%d 字符）", len(token))
                return token
            except CamoufoxTurnstileLoadError as exc:
                last_error = exc
                if self.proxy_pool is not None and self._current_proxy is not None:
                    self.proxy_pool.report_failure(
                        self._current_proxy, reason=str(exc)
                    )
                if attempt >= attempts:
                    raise
                self.logger.warning(
                    "Turnstile 加载失败，换代理重试 (%d/%d): %s",
                    attempt, attempts, exc,
                )
            except Exception:
                raise
            finally:
                self._cleanup()
        raise RuntimeError(f"Turnstile 尝试异常结束: {last_error}")

    # ---- 内部 ----

    def _get_token_once(self, *, email: str, password: str) -> str:
        try:
            from camoufox.sync_api import Camoufox
        except ImportError as exc:
            raise RuntimeError(
                "未安装 camoufox；请在本项目 venv 执行 "
                "`pip install camoufox[geoip] && python -m camoufox fetch`"
            ) from exc

        opts: dict = {
            # headless 指纹易被识别；Windows headless 还易 GPU 崩溃
            "headless": self.headless,
            "humanize": True,       # 内置贝塞尔轨迹人类化鼠标移动
            "block_webrtc": True,   # 防 WebRTC 泄漏真实 IP
            "i_know_what_im_doing": True,
            # 不传 ff_version：版本不匹配会被 Turnstile 拒绝
        }
        if os.name == "nt":
            # Windows 下软化 GPU 要求，防止渲染进程崩溃
            opts["firefox_user_prefs"] = {
                "gfx.webrender.all": False,
                "gfx.webrender.software": True,
                "layers.acceleration.disabled": True,
                "media.hardware-video-decoding.enabled": False,
            }

        # 代理 + 出口 IP 预解析（geoip 直接传 IP，跳过库内 5s 探测）
        proxy_url = ""
        if self.proxy_pool is not None:
            self.proxy_pool.ensure_valid()
            credential = self.proxy_pool.acquire()
            self._current_proxy = credential
            proxy_url = proxy_server_url(getattr(credential, "url", "") or "") or ""
        else:
            proxy_url = proxy_server_url(self.proxy) or ""
            self._current_proxy = None

        if proxy_url:
            # 带凭据的上游代理须经本地 pproxy 桥转发（与 drission 引擎一致）：
            # Firefox/Playwright 直接传 user:pass@host 的认证方式
            # 与部分上游代理（含本代理池）不兼容。
            if self._current_proxy is not None:
                from shared.core.proxy_bridge import AuthenticatedProxyBridge
                self._bridge = AuthenticatedProxyBridge(
                    self._current_proxy, logger=self.logger,
                ).start()
                proxy_url = bridge_url = self._bridge.url
            else:
                bridge_url = proxy_url
            opts["proxy"] = _build_camoufox_proxy(bridge_url)
            exit_ip = _resolve_exit_ip(proxy_url)
            if not exit_ip:
                raise CamoufoxTurnstileLoadError(
                    "代理出口 IP 解析失败（代理不可用或过慢）"
                )
            blocked, reason = is_blocked_exit(exit_ip)
            self.logger.info("%s (ip=%s)", reason, exit_ip)
            if blocked:
                raise CamoufoxTurnstileLoadError(reason)
            opts["geoip"] = exit_ip
            self.logger.info(
                "Camoufox 经代理启动，出口 %s（geoip 已对齐时区/语言）",
                exit_ip,
            )

        opts["window"] = (self.window_width, self.window_height)

        # pproxy 桥线程会把全局 asyncio policy 改成 WindowsSelectorEventLoopPolicy，
        # 导致 Playwright 主线程启动子进程时报 NotImplementedError；
        # 这里恢复 Proactor（仅 Windows）。
        if os.name == "nt" and hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        with Camoufox(**opts) as browser:
            # Camoufox 上下文管理器返回 Browser；需先建 context 再开页
            browser_context = browser.new_context(
                viewport={
                    "width": self.window_width,
                    "height": self.window_height,
                }
            )
            page = browser_context.new_page()

            def _safe_pageerror(_err):
                return None  # 空 location 的 pageerror 会崩 Node driver

            try:
                page.on("pageerror", _safe_pageerror)
            except Exception:
                pass

            loaded = page.goto(
                self.sign_up_url,
                timeout=min(60_000, int(self.timeout * 1000)),
                wait_until="domcontentloaded",
            )
            if loaded is None:
                raise CamoufoxTurnstileLoadError("注册页加载失败")

            if email and password:
                self._dismiss_cookie_consent(page)
                self._fill_form(page, email, password)

            return self._wait_for_token(page)

    def _dismiss_cookie_consent(self, page) -> None:
        """关闭 Cookie 同意弹框（Cookiebot / OneTrust / 通用横幅）。

        弹框会遮挡表单与 Turnstile，必须先点掉。移植自
        grok-register-panel 的 ``_dismiss_cookie_consent``，另补充
        ProxyScrape 实际使用的 Cookiebot 标准按钮 ID。
        """
        js = r"""(() => {
  // Cookiebot（ProxyScrape 在用）：同意全部按钮的标准 ID
  const cookiebot = document.querySelector(
    '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll,'
    + '#CybotCookiebotDialogBodyButtonAccept'
  );
  if (cookiebot) { cookiebot.click(); return 'Cookiebot'; }
  // OneTrust
  const oneTrust = document.querySelector(
    '#onetrust-accept-btn-handler, #accept-recommended-btn-handler'
  );
  if (oneTrust) { oneTrust.click(); return 'OneTrust'; }
  // 通用：按文本匹配 Accept / 同意类按钮
  const btns = document.querySelectorAll('button, a, [role="button"]');
  for (const b of btns) {
    const t = (b.innerText || b.textContent || '').trim().toLowerCase();
    if (
      t === 'accept all' || t === 'accept' || t === 'agree'
      || t === 'allow all' || t === 'allow'
      || t === '同意' || t === '全部接受' || t === '接受' || t === '允许'
    ) {
      b.click(); return 'generic:' + t;
    }
  }
  return '';
})()"""
        for attempt in range(3):
            try:
                dismissed = str(page.evaluate(js) or "")
                if dismissed:
                    self.logger.info("已关闭 Cookie 同意弹框: %s", dismissed)
                    time.sleep(1.0)
                    return
            except Exception:
                pass
            time.sleep(2.0)

    def _fill_form(self, page, email: str, password: str) -> None:
        """预填注册表单（Camoufox humanize 已处理鼠标轨迹）。"""
        import random

        email_input = page.locator('input[type="email"]').first
        password_inputs = page.locator('input[type="password"]')
        try:
            email_input.wait_for(state="visible", timeout=10_000)
            count = password_inputs.count()
        except Exception:
            return
        if count < 2:
            return
        # 逐字符输入（Playwright type 自带按键级事件 + delay）
        for locator, text in (
            (email_input, email),
            (password_inputs.nth(0), password),
            (password_inputs.nth(1), password),
        ):
            locator.click(delay=random.uniform(60, 140))
            locator.type(text, delay=random.uniform(60, 130))
            time.sleep(random.uniform(0.4, 0.9))

    def _wait_for_token(self, page) -> str:
        """轮询 token；未通过时按坐标点击 Turnstile 复选框。"""
        deadline = time.monotonic() + self.timeout
        clicked = False
        last_click_at = -100.0
        rounds = 0
        while time.monotonic() < deadline:
            rounds += 1
            try:
                token = str(page.evaluate(_TOKEN_JS) or "").strip()
            except Exception:
                token = ""
            if len(token) >= _MIN_TOKEN_LEN:
                return token

            now = time.monotonic()
            if (
                self.auto_click
                and (not clicked or now - last_click_at >= self.click_interval + 2)
            ):
                try:
                    self._click_turnstile(page)
                except Exception as exc:
                    self.logger.debug("点击 Turnstile 失败: %s", exc)
                clicked = True
                last_click_at = now
                time.sleep(3.0)
                continue
            time.sleep(2.0)
        raise TimeoutError(
            f"等待 Turnstile 验证超时（{self.timeout:.0f}s，"
            f"轮询 {rounds} 次）。请确认窗口中验证是否被人工拦截。"
        )

    def _click_turnstile(self, page) -> None:
        """坐标点击 Turnstile 复选框（iframe 左侧 24px 垂直居中）。

        双策略：
        1. 遍历 frames 定位 challenges.cloudflare.com frame，
           在 frame 内 body (24, h/2) 点击；
        2. frame 点击失败则取 iframe bounding box 在 page 级坐标点击。
        """
        turnstile_frame = None
        for frame in page.frames:
            url = str(frame.url or "")
            if (
                "challenges.cloudflare.com" in url
                or "turnstile" in url.lower()
            ):
                turnstile_frame = frame
                break
        if turnstile_frame is None:
            self.logger.debug("Turnstile frame 未找到")
            return

        # 策略 1：frame 内 body 坐标点击（Playwright frame 无 mouse 对象，
        # 用 locator.click(position=...) 让 Playwright 计算真实鼠标事件）
        try:
            body_info = turnstile_frame.evaluate(
                "() => { const b = document.body; if (!b) return null;"
                " const r = b.getBoundingClientRect();"
                " return {w: r.width, h: r.height}; }"
            )
            if body_info and body_info.get("w", 0) > 0:
                x = 24.0
                y = float(body_info["h"]) / 2
                turnstile_frame.locator("body").click(
                    position={"x": x, "y": y}, timeout=3000,
                )
                self.logger.debug("已点击 Turnstile frame body (%.0f, %.0f)", x, y)
                return
        except Exception as exc:
            self.logger.debug("frame 内点击失败: %s", exc)

        # 策略 2：page 级 iframe 坐标点击
        try:
            iframe_el = page.query_selector(
                'iframe[src*="challenges.cloudflare.com"],'
                ' iframe[src*="turnstile"]'
            )
            if iframe_el:
                box = iframe_el.bounding_box()
                if box and box["width"] > 0:
                    px = box["x"] + 24.0
                    py = box["y"] + box["height"] / 2
                    page.mouse.move(px - 40, py - 25)
                    page.mouse.move(px, py, steps=12)
                    page.mouse.down()
                    time.sleep(0.06)
                    page.mouse.up()
                    self.logger.debug(
                        "已在 page 级点击 Turnstile iframe (%.0f, %.0f)", px, py
                    )
        except Exception as exc:
            self.logger.debug("page 级 iframe 点击失败: %s", exc)

    def _cleanup(self) -> None:
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception:
                pass
            self._bridge = None
        self._current_proxy = None

    def close(self) -> None:
        pass


__all__ = [
    "CamoufoxTurnstileLoadError",
    "ManualCamoufoxTurnstileProvider",
]
