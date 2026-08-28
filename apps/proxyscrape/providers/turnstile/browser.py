"""基于 Playwright 可见浏览器的 Turnstile 人工验证提供者。

本实现不会自动解题、调用打码服务或修改浏览器自动化特征。程序只负责：

1. 打开真实、可见的 Chromium 窗口（可指定项目内的自定义内核）；
2. 预填本次注册邮箱和密码，并减少与注册无关的页面资源；
3. 等待用户亲自完成 Turnstile；
4. 读取页面写入 ``cf-turnstile-response`` 隐藏字段的 token。

token 单次使用且有效期很短，调用方应在返回后立即消费。若目标站点把
token 与浏览器会话绑定，将 token 交给另一 HTTP 会话仍可能被拒绝；这不在
本 provider 的职责范围内。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

from shared.core.proxy import proxy_server_url
from shared.core.proxy_pool import ProxyPool
from shared.models.credential import ProxyCredential
from shared.providers.base import TurnstileProvider
from apps.proxyscrape.providers.turnstile.network import (
    TurnstileNetworkMonitor,
    apply_nonessential_blocking,
    is_turnstile_url,
)

SIGN_UP_URL = "https://dashboard.proxyscrape.com/v2/sign-up"
_TOKEN_SELECTOR = "input[name='cf-turnstile-response']"
_POLL_INTERVAL = 0.25
_MIN_WINDOW_WIDTH = 320
_MIN_WINDOW_HEIGHT = 240
_BROWSER_RUN_LOCK = threading.Lock()


class TurnstilePageLoadError(RuntimeError):
    """注册页或 Turnstile 组件未正常加载，可串行切换代理重试。"""


class ManualBrowserTurnstileProvider(TurnstileProvider):
    """在可见 Playwright Chromium 中等待用户完成人机验证。"""

    def __init__(
        self,
        *,
        sign_up_url: str = SIGN_UP_URL,
        headless: bool = False,
        timeout: float = 120.0,
        window_size: str = "1280,900",
        user_data_dir: str = "",
        executable_path: str = "",
        block_nonessential: bool = True,
        proxy_attempts: int = 3,
        proxy_pool: ProxyPool | None = None,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        """
        :param sign_up_url:  包含 Turnstile 组件的页面地址。
        :param headless:     人工验证必须为 False；传 True 会立即报错。
        :param timeout:      页面加载完成后等待组件和人工验证的总秒数。
        :param window_size:  浏览器窗口尺寸，格式为 ``宽,高``。
        :param user_data_dir: 可选的专用 Chromium 用户数据目录。留空时使用
                              临时上下文；不要指向正在使用的 Chrome 默认目录。
        :param executable_path: 可选的 Chromium 可执行文件路径。留空时使用
                                Playwright 自带的 Chromium。
        :param block_nonessential: 通过 CDP 屏蔽旗帜、统计和广告资源；不会
                                   屏蔽或改写 Turnstile 请求。
        :param proxy_attempts: Turnstile 组件网络加载失败时，最多串行尝试的
                               代理条数；不是并发数。
        :param proxy_pool:    代理池；传入后 Chromium 的全部网络请求均经代理，
                            代理池过期/不可用时不会回退到直连。
        """
        if headless:
            raise ValueError("人工 Turnstile 验证不支持 headless=true")
        if not str(sign_up_url or "").strip():
            raise ValueError("Turnstile 页面地址不能为空")

        parsed_timeout = float(timeout)
        if parsed_timeout <= 0:
            raise ValueError("Turnstile 等待超时必须大于 0 秒")

        self.sign_up_url = str(sign_up_url).strip()
        self.headless = False
        self.timeout = parsed_timeout
        self.window_size = str(window_size)
        self.window_width, self.window_height = self._parse_window_size(
            self.window_size
        )
        self.user_data_dir = str(user_data_dir or "").strip()
        self.executable_path = self._resolve_executable_path(executable_path)
        self.block_nonessential = bool(block_nonessential)
        self.proxy_attempts = int(proxy_attempts)
        if self.proxy_attempts <= 0:
            raise ValueError("Turnstile 代理尝试次数必须大于 0")
        self.proxy_pool = proxy_pool
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)

        # 使用 Any 避免模块导入时强制加载 Playwright；依赖缺失时在实际调用
        # get_token() 时给出明确安装提示，Mock provider 和其他测试不受影响。
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None
        self._current_proxy: ProxyCredential | None = None
        self._network_session: Any | None = None
        self._network_monitor: TurnstileNetworkMonitor | None = None

    def get_token(self, *, email: str = "", password: str = "") -> str:
        """串行执行一次可见浏览器人工验证。"""
        with _BROWSER_RUN_LOCK:
            return self._get_token_serial(email=email, password=password)

    def _get_token_serial(self, *, email: str = "", password: str = "") -> str:
        """打开可见浏览器，等待用户完成 Turnstile 并返回新鲜 token。

        组件加载失败时会关闭当前浏览器，再串行选择下一条代理；任何时刻
        都只有一个浏览器实例。组件已正常显示但用户未完成验证时不会换代理。
        """
        if bool(email) != bool(password):
            raise ValueError("预填注册表单时 email 和 password 必须同时提供")

        attempts = self.proxy_attempts if self.proxy_pool is not None else 1
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            # provider 实例可重复使用；每次尝试前清理可能残留的旧资源。
            self.close()
            self._current_proxy = None
            try:
                page = self._open_browser()
                deadline = time.monotonic() + self.timeout
                self._prepare_page_network(page)
                self._navigate(page, deadline)
                self._fill_registration_form(
                    page,
                    email=email,
                    password=password,
                    deadline=deadline,
                )
                token_locator = self._wait_for_widget(page, deadline)

                self.logger.info(
                    "已打开验证页面，请在浏览器窗口中亲自完成 Turnstile... "
                    "等待中（总超时 %.0fs）",
                    self.timeout,
                )
                token = self._wait_for_token(page, token_locator, deadline)
                if self.proxy_pool is not None and self._current_proxy is not None:
                    self.proxy_pool.report_success(self._current_proxy)

                # 不得记录 token 本身，避免凭据进入日志。
                self.logger.info("已获取 Turnstile token（%d 字符）", len(token))
                return token
            except TurnstilePageLoadError as exc:
                last_error = exc
                self._report_current_proxy_failure(exc)
                if attempt >= attempts:
                    raise
                self.logger.warning(
                    "验证组件加载失败，将关闭浏览器并串行切换下一条代理 "
                    "(%d/%d): %s",
                    attempt,
                    attempts,
                    exc,
                )
            except Exception as exc:
                self._report_current_proxy_failure(exc)
                raise
            finally:
                self.close()

        # 防御性分支：循环只会 return 或 raise。
        raise RuntimeError(f"Turnstile 代理尝试异常结束: {last_error}")

    @property
    def current_proxy(self) -> ProxyCredential | None:
        """本次浏览器验证选中的代理（仅用于诊断/会话协调）。"""
        return self._current_proxy

    def close(self) -> None:
        """关闭页面上下文、浏览器与 Playwright driver；可安全重复调用。"""
        context, browser, playwright = (
            self._context,
            self._browser,
            self._playwright,
        )
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._network_session = None
        self._network_monitor = None

        # 持久化上下文的 close() 会同时关闭其浏览器；临时上下文则在之后
        # 再显式关闭 browser。清理异常不应覆盖原始验证错误。
        if context is not None:
            try:
                context.close()
            except Exception:
                self.logger.debug("关闭 Playwright context 时发生可忽略错误", exc_info=True)
        if browser is not None:
            try:
                browser.close()
            except Exception:
                self.logger.debug("关闭 Playwright browser 时发生可忽略错误", exc_info=True)
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                self.logger.debug("停止 Playwright 时发生可忽略错误", exc_info=True)

    # ---- 浏览器生命周期 ----

    def _start_playwright(self):
        """延迟导入并启动 Playwright，便于其他 provider 独立使用。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "未安装 Playwright。请先执行 `pip install -r requirements.txt`，"
                "再执行 `python -m playwright install chromium`。"
            ) from exc

        try:
            return sync_playwright().start()
        except Exception as exc:
            raise RuntimeError(f"启动 Playwright 失败: {exc}") from exc

    def _open_browser(self):
        """启动可见 Chromium，并返回用于验证的页面。"""
        self._playwright = self._start_playwright()
        chromium = self._playwright.chromium
        launch_args = [
            f"--window-size={self.window_width},{self.window_height}",
        ]
        launch_options: dict[str, Any] = {
            "headless": False,
            "args": launch_args,
        }
        if self.proxy_pool is not None:
            self._current_proxy = self.proxy_pool.acquire()
            launch_options["proxy"] = self.proxy_pool.to_playwright_proxy(
                self._current_proxy
            )
            self.logger.info(
                "Turnstile 浏览器经代理 %s",
                self.proxy_pool.safe_label(self._current_proxy),
            )
        else:
            server_url = proxy_server_url(self.proxy)
            if server_url:
                launch_options["proxy"] = {"server": server_url}
                self.logger.info("Turnstile 浏览器经默认代理 %s", server_url)
        if self.executable_path:
            launch_options["executable_path"] = self.executable_path
            self.logger.info("使用指定 Chromium: %s", self.executable_path)

        try:
            if self.user_data_dir:
                profile_dir = os.path.abspath(
                    os.path.expandvars(os.path.expanduser(self.user_data_dir))
                )
                self._context = chromium.launch_persistent_context(
                    user_data_dir=profile_dir,
                    no_viewport=True,
                    **launch_options,
                )
                pages = list(self._context.pages)
                self._page = pages[0] if pages else self._context.new_page()
            else:
                self._browser = chromium.launch(**launch_options)
                self._context = self._browser.new_context(no_viewport=True)
                self._page = self._context.new_page()
        except Exception as exc:
            if self.executable_path:
                hint = f"请确认自定义 Chromium 可正常运行: {self.executable_path}"
            else:
                hint = "请确认已执行 `python -m playwright install chromium`"
            raise RuntimeError(f"启动 Chromium 失败。{hint}: {exc}") from exc

        return self._page

    def _prepare_page_network(self, page) -> None:
        """安装 challenge 诊断，并可选精简非必要资源。"""
        monitor = TurnstileNetworkMonitor()
        monitor.attach(page)
        self._network_monitor = monitor
        if self.block_nonessential:
            self._network_session = apply_nonessential_blocking(
                self._context,
                page,
                logger=self.logger,
            )

    def _navigate(self, page, deadline: float) -> None:
        """打开验证页并把窗口置前。"""
        self._ensure_proxy_valid()
        try:
            page.goto(
                self.sign_up_url,
                wait_until="domcontentloaded",
                timeout=self._remaining_ms(deadline),
            )
            page.bring_to_front()
        except Exception as exc:
            self._raise_if_page_closed(page)
            raise TurnstilePageLoadError(
                f"Turnstile 页面加载失败: {exc}"
            ) from exc

    def _fill_registration_form(
        self,
        page,
        *,
        email: str,
        password: str,
        deadline: float,
    ) -> None:
        """等待 React 表单出现并预填邮箱和两次密码，不勾选条款。"""
        if not email and not password:
            return

        email_input = page.locator('input[type="email"]').first
        password_inputs = page.locator('input[type="password"]')
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            self._ensure_proxy_valid()
            self._raise_if_page_closed(page)
            try:
                if email_input.count() > 0 and password_inputs.count() >= 2:
                    fill_timeout = min(3000, self._remaining_ms(deadline))
                    email_input.fill(email, timeout=fill_timeout)
                    password_inputs.nth(0).fill(password, timeout=fill_timeout)
                    password_inputs.nth(1).fill(password, timeout=fill_timeout)
                    self.logger.info("已预填注册邮箱和两次密码（密码不写入日志）")
                    return
            except Exception as exc:
                self._raise_if_page_closed(page)
                last_error = exc
            self._sleep_until(deadline)

        detail = f"，最后错误: {last_error}" if last_error else ""
        raise TurnstilePageLoadError(
            f"页面在 {self.timeout:.0f}s 内未出现可填写的注册表单{detail}"
        )

    # ---- Turnstile 状态等待 ----

    def _wait_for_widget(self, page, deadline: float):
        """等待 Turnstile 标准响应字段加入 DOM。"""
        locator = page.locator(_TOKEN_SELECTOR).first

        while time.monotonic() < deadline:
            self._ensure_proxy_valid()
            self._raise_if_page_closed(page)
            try:
                if locator.count() > 0:
                    return locator
            except Exception as exc:
                self._raise_if_page_closed(page)
                raise RuntimeError(f"检测 Turnstile 组件失败: {exc}") from exc
            self._sleep_until(deadline)

        network_detail = (
            self._network_monitor.summary()
            if self._network_monitor is not None
            else "未启用 Turnstile 网络诊断"
        )
        raise TurnstilePageLoadError(
            f"页面在 {self.timeout:.0f}s 内未出现 Turnstile 响应字段 "
            f"({_TOKEN_SELECTOR})；{network_detail}"
        )

    def _wait_for_token(self, page, locator, deadline: float) -> str:
        """等待人工验证完成后隐藏字段出现非空值。"""
        while time.monotonic() < deadline:
            self._ensure_proxy_valid()
            self._raise_if_page_closed(page)
            try:
                if locator.count() > 0:
                    value = locator.input_value(timeout=min(500, self._remaining_ms(deadline)))
                    token = str(value or "").strip()
                    if token:
                        return token
            except Exception as exc:
                # 小部件可能在 challenge 刷新时短暂重建；只要页面仍打开就
                # 继续等待。浏览器/页面关闭则立即给出明确错误。
                self._raise_if_page_closed(page)
                self.logger.debug("读取 Turnstile 响应字段失败，将继续等待: %s", exc)
            self._sleep_until(deadline)

        has_challenge_frame = any(
            is_turnstile_url(getattr(frame, "url", ""))
            for frame in getattr(page, "frames", [])
        )
        if not has_challenge_frame and self._network_monitor is not None:
            raise TurnstilePageLoadError(
                "Turnstile 响应字段已创建，但验证框未加载；"
                + self._network_monitor.summary()
            )
        raise TimeoutError(
            f"等待用户完成 Turnstile 超时（{self.timeout:.0f}s）。"
            "请确认浏览器窗口仍打开且验证已完成。"
        )

    def _report_current_proxy_failure(self, exc: Exception) -> None:
        if self.proxy_pool is not None and self._current_proxy is not None:
            self.proxy_pool.report_failure(
                self._current_proxy,
                reason=str(exc),
            )

    def _ensure_proxy_valid(self) -> None:
        """长时间等待人工验证时也持续检查代理池截止时间。"""
        if self.proxy_pool is not None:
            self.proxy_pool.ensure_valid()

    @staticmethod
    def _raise_if_page_closed(page) -> None:
        """页面或浏览器已关闭时转换为稳定、可读的异常。"""
        try:
            closed = bool(page.is_closed())
        except Exception as exc:
            raise RuntimeError("无法访问 Playwright 页面，浏览器可能已关闭") from exc
        if closed:
            raise RuntimeError("浏览器窗口已被关闭，Turnstile 验证未完成")

    @staticmethod
    def _remaining_ms(deadline: float) -> int:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Turnstile 等待时间已耗尽")
        return max(1, int(remaining * 1000))

    @staticmethod
    def _sleep_until(deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(_POLL_INTERVAL, remaining))

    @staticmethod
    def _parse_window_size(value: str) -> tuple[int, int]:
        """校验并解析 ``宽,高`` 字符串。"""
        match = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", str(value or ""))
        if not match:
            raise ValueError("浏览器窗口尺寸必须使用 `宽,高` 格式，例如 1280,900")

        width, height = int(match.group(1)), int(match.group(2))
        if width < _MIN_WINDOW_WIDTH or height < _MIN_WINDOW_HEIGHT:
            raise ValueError(
                f"浏览器窗口尺寸不能小于 {_MIN_WINDOW_WIDTH},{_MIN_WINDOW_HEIGHT}"
            )
        return width, height

    @staticmethod
    def _resolve_executable_path(value: str) -> str:
        """展开并校验可选的 Chromium 可执行文件路径。"""
        raw_path = str(value or "").strip()
        if not raw_path:
            return ""

        resolved_path = os.path.abspath(
            os.path.expandvars(os.path.expanduser(raw_path))
        )
        if not os.path.isfile(resolved_path):
            raise FileNotFoundError(f"Chromium 可执行文件不存在: {resolved_path}")
        return resolved_path
