"""基于 Camoufox（反检测 Firefox）+ Playwright 的 xAI（Grok）注册页驱动。

过盾配置与本项目 ProxyScrape / Bitdeer 的 Camoufox 实现一致：``humanize=True``
内置人类化鼠标轨迹、``block_webrtc=True`` 防真实 IP 泄漏、默认 headed（headless
指纹易被识别）、不传 ``ff_version``（版本与引擎不匹配时 Turnstile 直接拒绝）。

与那两者的区别在生命周期：注册产物是 ``sso`` cookie 而不是一次性 token，浏览器
必须跨「打开注册页 → 填邮箱 → 填验证码 → 填资料过 Turnstile → 等 sso」五步存活。

流程迁移自 grok-register-panel；参考项目经 DrissionPage 兼容层操作页面，这里直接
用 Playwright 原生 API，注入的选择器与状态字符串见 :mod:`page_scripts`。

页面元素由 ``page_scripts`` 的 ``FIND_*`` 脚本定位（``evaluate_handle`` 取回
ElementHandle），点击与填值一律交给 :mod:`shared.browser.human_input`，与
ProxyScrape / Bitdeer 共用同一套输入节奏。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any
from urllib.parse import urlparse

from apps.grok.providers import page_scripts as js
from shared.browser.human_input import HumanInput, PlaywrightBackend
from shared.core.exit_check import format_exit, log_exit, resolve_exit_ip
from shared.core.proxy import proxy_server_url

SIGNUP_URL = "https://accounts.x.ai/sign-up?redirect=grok-com"

_CF_FIRST_RETRY_AFTER = 3.0  # 检测到 Turnstile 卡住后多久开始主动点击
_CF_RETRY_INTERVAL = 8.0     # 两次主动点击的最小间隔
_CF_MAX_ROUNDS = 3           # 同一页反复点 Turnstile 的上限，超过说明该出口已被风控


class SignUpError(RuntimeError):
    """注册流程在浏览器侧失败。"""


class EmailRejectedError(SignUpError):
    """邮箱提交后页面未前进（多为域名被拒），应换邮箱重试。"""


class TurnstileTimeoutError(SignUpError):
    """Turnstile 长时间未通过，建议更换出口。"""


class GrokSignUpBrowser:
    """驱动 Camoufox 走完 accounts.x.ai 的邮箱注册流程。"""

    def __init__(
        self,
        *,
        signup_url: str = SIGNUP_URL,
        headless: bool = False,
        window_size: str = "1280,900",
        proxy: str = "",
        step_timeout: float = 60.0,
        profile_timeout: float = 45.0,
        sso_timeout: float = 45.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.signup_url = signup_url
        self.headless = bool(headless)
        parts = str(window_size).split(",")
        self.window_width = int(parts[0])
        self.window_height = int(parts[1]) if len(parts) > 1 else 900
        self.step_timeout = float(step_timeout)
        self.profile_timeout = float(profile_timeout)
        self.sso_timeout = float(sso_timeout)
        for name, value in (
            ("step_timeout", self.step_timeout),
            ("profile_timeout", self.profile_timeout),
            ("sso_timeout", self.sso_timeout),
        ):
            if value <= 0:
                raise ValueError(f"{name} 必须大于 0 秒")
        self.logger = logger or logging.getLogger(__name__)

        # 带认证的代理经 pproxy 回环桥转发（Firefox 不支持 user:pass@host）
        self._bridge = None
        self._proxy_url = ""
        raw = proxy_server_url(proxy or "") or ""
        if raw:
            if "@" in raw:
                from shared.core.proxy_bridge import AuthenticatedProxyBridge
                from shared.models.credential import ProxyCredential

                self._bridge = AuthenticatedProxyBridge(
                    ProxyCredential.from_url(raw), logger=self.logger
                ).start()
                self._proxy_url = self._bridge.url
            else:
                self._proxy_url = raw

        self._camoufox = None
        self._browser = None
        self._context = None
        self._page = None
        self._human_input: HumanInput | None = None

    # ---- 生命周期 ----

    def __enter__(self) -> "GrokSignUpBrowser":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.stop()
        return False

    def start(self) -> None:
        if self._browser is not None:
            return
        try:
            from camoufox.sync_api import Camoufox
        except ImportError as exc:
            raise RuntimeError(
                "未安装 camoufox；请在本项目 venv 执行 "
                "`pip install camoufox[geoip] && python -m camoufox fetch`"
            ) from exc

        opts: dict = {
            "headless": self.headless,
            "humanize": True,
            "block_webrtc": True,
            "i_know_what_im_doing": True,
            "window": (self.window_width, self.window_height),
        }
        if os.name == "nt":
            opts["firefox_user_prefs"] = {
                "gfx.webrender.all": False,
                "gfx.webrender.software": True,
                "layers.acceleration.disabled": True,
                "media.hardware-video-decoding.enabled": False,
            }
        if self._proxy_url:
            opts["proxy"] = _camoufox_proxy(self._proxy_url)
            # 不开 geoip，时区/语言/经纬度会保持本机值，与代理出口 IP 对不上。
            # 自己先探一次出口：既能把「代理到底走到哪」打进日志，又省掉
            # Camoufox 内部那次 5s 探测。探不到就退回让库自己查。
            exit_ip = resolve_exit_ip(self._proxy_url)
            if exit_ip:
                opts["geoip"] = exit_ip
                self.logger.info("代理已启用: 出口 %s", format_exit(exit_ip))
            else:
                opts["geoip"] = True
                self.logger.warning("出口 IP 探测失败，改由 Camoufox 自行查询 geoip")
        else:
            log_exit(self.logger, "")

        # pproxy 桥会把全局 asyncio policy 换成 Selector；Windows 上 Playwright
        # 主线程需要 Proactor，这里恢复回去。
        if os.name == "nt" and hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        self._camoufox = Camoufox(**opts)
        try:
            self._browser = self._camoufox.__enter__()
            self._context = self._browser.new_context(
                viewport={"width": self.window_width, "height": self.window_height}
            )
            self._page = self._context.new_page()
        except BaseException:
            try:
                self._camoufox.__exit__(None, None, None)
            except Exception:
                pass
            self._camoufox = None
            self._browser = None
            raise

        # location 为空的 pageerror 会让 Node driver 崩溃，必须吞掉
        self._page.on("pageerror", lambda err: None)
        self.logger.info("浏览器已启动")

    def stop(self) -> None:
        if self._browser is not None:
            try:
                if self._context is not None:
                    self._context.close()
            except Exception as exc:
                self.logger.warning("关闭 context 失败: %s", exc)
            try:
                self._camoufox.__exit__(None, None, None)
            except Exception as exc:
                self.logger.warning("关闭浏览器失败: %s", exc)
            self._camoufox = None
            self._browser = None
            self._context = None
            self._page = None
            self._human_input = None
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception as exc:
                self.logger.warning("关闭代理桥失败: %s", exc)
            self._bridge = None
        self.logger.info("浏览器已关闭")

    @property
    def current_url(self) -> str:
        if self._page is None:
            return ""
        try:
            return self._page.url
        except Exception:
            return ""

    # ---- 注册步骤 ----

    def open_signup_page(self) -> None:
        """打开注册页并确保邮箱输入框已渲染。"""
        page = self._require_page()
        page.goto(self.signup_url, wait_until="domcontentloaded", timeout=60_000)
        if "x.ai" not in self.current_url:
            raise SignUpError(f"打开注册页失败，当前 URL: {self.current_url or '空'}")
        self._dismiss_cookie_consent()
        if not self._wait_true(js.SHELL_READY, 8.0, also=js.HAS_EMAIL_FORM):
            self.logger.warning("注册页壳为空，reload 恢复")
            self._reload_signup()
        if self._eval(js.HAS_EMAIL_FORM):
            return
        self._click_email_entry()
        if self._wait_true(js.HAS_EMAIL_FORM, 8.0):
            return
        self.logger.warning("点击邮箱注册后仍无输入框，reload 重试")
        self._reload_signup()
        self._click_email_entry()
        if not self._wait_true(js.HAS_EMAIL_FORM, 8.0):
            raise SignUpError(f"未找到邮箱输入框，最后 URL: {self.current_url}")

    def fill_email_and_submit(self, email: str) -> None:
        """填邮箱并提交，直到确认页面已离开邮箱输入阶段。

        邮箱只在「框里没有正确值」时才重新输入一次：拟人化输入要花好几秒，
        每轮重填会把这一步拖成分钟级，也没有必要。
        """
        deadline = time.monotonic() + self.step_timeout
        last_state = "init"
        blank_since: float | None = None
        filled = False
        while time.monotonic() < deadline:
            if not filled:
                node, _, state = self._locate(js.FIND_EMAIL_INPUT)
                if node is None:
                    last_state = state or "not-ready"
                    now = time.monotonic()
                    if last_state == "blank":
                        blank_since = blank_since or now
                        if now - blank_since >= 5:
                            self._reload_signup()
                            self._click_email_entry()
                            blank_since = None
                            continue
                    elif last_state == "not-ready":
                        self._click_email_entry()
                    time.sleep(0.5)
                    continue
                blank_since = None
                self._human().type_text(node, email)
                if not self._eval_safe(js.EMAIL_VALUE_OK, email):
                    last_state = "fill-failed"
                    time.sleep(0.5)
                    continue
                filled = True
                last_state = "filled"

            time.sleep(0.8)
            if not self._submit_email():
                time.sleep(0.5)
                continue
            if self._wait_true(js.EMAIL_PAGE_ADVANCED, 4.0):
                self.logger.info("已填写邮箱并提交: %s", email)
                return
            self.logger.debug("已点击注册但页面未前进，重试提交")
            # 页面可能被重置（React 重挂载或 reload），值没了就得重填
            if not self._eval_safe(js.EMAIL_VALUE_OK, email):
                filled = False
        raise EmailRejectedError(
            f"邮箱提交后页面未前进（{self.step_timeout:.0f}s，last={last_state}），"
            "多为邮箱域名被拒，建议换邮箱重试"
        )

    def _submit_email(self) -> bool:
        """点提交按钮；页面没有按钮时退回表单 submit / Enter。"""
        node, text, state = self._locate(js.FIND_EMAIL_SUBMIT)
        if node is not None:
            self._human().click(node)
            self.logger.debug("已点击邮箱提交按钮: %s", text[:40])
            return True
        if state == "fallback":
            done = str(self._eval_safe(js.SUBMIT_EMAIL_FALLBACK) or "")
            if done:
                self.logger.debug("页面无提交按钮，走兜底提交: %s", done)
                return True
        return False

    def resend_code(self) -> bool:
        """点击「重新发送验证码」；页面上没有该按钮时返回 False。"""
        node, text, _ = self._locate(js.FIND_RESEND_CODE)
        if node is None:
            return False
        self._human().click(node)
        self.logger.info("已点击重新发送验证码: %s", text[:40])
        return True

    def fill_code_and_submit(self, code: str) -> None:
        """填验证码并提交。xAI 的码形如 ``XSB-802``，填表时要去掉连字符。

        xAI 有时会在提交邮箱后直接跳到资料页，不再要求输入验证码（邮件照发）。
        这种情况下页面上没有任何验证码框，干等只会白白耗掉整个步骤超时。
        """
        clean = str(code).replace("-", "").strip()
        if not clean:
            raise SignUpError("验证码为空")
        deadline = time.monotonic() + self.step_timeout
        last_state = "init"
        filled = False
        while time.monotonic() < deadline:
            if not filled:
                node, _, state = self._locate(js.FIND_CODE_INPUT, len(clean))
                if node is None:
                    if self._eval_safe(js.HAS_PROFILE_FORM):
                        self.logger.info("页面已跳到资料页，本轮无需输入验证码")
                        return
                    last_state = state or "not-ready"
                    time.sleep(0.5)
                    continue
                human = self._human()
                if state == "boxes":
                    # 分格框：点第一格后一路敲下去，焦点会自动跳格
                    human.click(node)
                    human.pause(0.2, 0.5)
                    human.type_keys(clean)
                else:
                    human.type_text(node, clean)
                value = str(self._eval_safe(js.CODE_VALUE, len(clean)) or "")
                if value != clean:
                    last_state = f"fill-failed:{value or '空'}"
                    time.sleep(0.5)
                    continue
                filled = True
                last_state = "filled"

            node, text, state = self._locate(js.FIND_CODE_SUBMIT)
            if node is not None:
                self._human().click(node)
                self.logger.info("已填写验证码并提交: %s（%s）", code, text[:30])
                time.sleep(1.5)
                return
            if state == "no-button":
                # 分格框填满后页面自行提交，没有按钮属正常
                self.logger.info("已填写验证码，页面无提交按钮（自动提交）: %s", code)
                time.sleep(1.5)
                return
            time.sleep(0.5)
        self.logger.warning(
            "验证码步骤超时，当前页面输入框: %s",
            self._eval_safe(js.DESCRIBE_INPUTS) or "(取不到)",
        )
        raise SignUpError(f"验证码已获取但自动填写/提交失败: {last_state}")

    def fill_profile_and_submit(
        self, *, given_name: str, family_name: str, password: str
    ) -> None:
        """填资料页姓名/密码，等 Turnstile 通过后提交。

        表单只填一次：重填会重置 React 受控组件状态，也会让已通过的 Turnstile 失效。
        """
        deadline = time.monotonic() + self.profile_timeout
        filled = False
        form_seen = False
        cf_rounds = 0
        cf_waiting_since: float | None = None
        last_cf_click = 0.0
        last_state = "init"
        while time.monotonic() < deadline:
            if not filled:
                fields, state = self._locate_fields(
                    js.FIND_PROFILE_FIELDS, ("given", "family", "secret")
                )
                if state or not all(fields.values()):
                    last_state = state or "not-ready"
                    time.sleep(0.5)
                    continue
                form_seen = True
                human = self._human()
                for key, value in (
                    ("given", given_name),
                    ("family", family_name),
                    ("secret", password),
                ):
                    human.type_text(fields[key], value)
                    human.pause(0.3, 0.8)
                filled = True
                last_state = "filled"
                self.logger.info("资料页已填写，准备提交")

            node, _, last_state = self._locate(js.FIND_PROFILE_SUBMIT)
            if node is not None:
                self._human().click(node)
                self.logger.info("资料页已提交")
                return
            if last_state.startswith("wait-cloudflare"):
                now = time.monotonic()
                cf_waiting_since = cf_waiting_since or now
                if self._should_click_turnstile(cf_waiting_since, last_cf_click, now):
                    cf_rounds += 1
                    if cf_rounds > _CF_MAX_ROUNDS:
                        raise TurnstileTimeoutError(
                            f"资料页 Turnstile 连续 {_CF_MAX_ROUNDS} 轮未通过，建议更换出口"
                        )
                    self.logger.info(
                        "等待 Cloudflare 人机验证...（第 %d/%d 轮，token 长度 %s）",
                        cf_rounds, _CF_MAX_ROUNDS, last_state.partition(":")[2] or "0",
                    )
                    self._click_turnstile()
                    last_cf_click = time.monotonic()
                time.sleep(0.8)
                continue
            time.sleep(0.5)

        if last_state.startswith("wait-cloudflare"):
            raise TurnstileTimeoutError(f"资料页 Turnstile 超时: {last_state}")
        if not form_seen:
            raise SignUpError("资料页表单未就绪：超时未出现姓名/密码输入框")
        raise SignUpError(f"资料页提交失败: {last_state}")

    def wait_for_sso_cookie(self, *, email: str, password: str) -> str:
        """等注册完成写下的 ``sso`` cookie。

        关键：看到「正在登录」不要立刻导航去 grok.com。那会打断 accounts.x.ai 的
        redirect / Set-Cookie 链，结果只剩匿名 cookie——这是参考项目记录的线上首要
        失败原因。这里的推进顺序是：原地轮询 → 落到登录页就用账密登录 → 最后才
        轻推一次 grok.com。
        """
        deadline = time.monotonic() + self.sso_timeout
        last_resubmit = 0.0
        last_cf_click = 0.0
        signin_attempts = 0
        nudged = False
        started = time.monotonic()
        seen_names: set[str] = set()
        while time.monotonic() < deadline:
            sso, names = self._read_sso_cookie()
            seen_names |= names
            if sso:
                self.logger.info("已获取到 sso cookie")
                return sso

            now = time.monotonic()
            if self._eval_safe(js.SIGNING_IN):
                time.sleep(0.4)
                continue

            if self._eval_safe(js.IS_FINAL_SIGNUP_PAGE) and now - last_resubmit >= 2.5:
                last_resubmit = now
                node, _, state = self._locate(js.FIND_PROFILE_SUBMIT)
                if node is not None:
                    self._human().click(node)
                elif state.startswith("wait-cloudflare") and now - last_cf_click >= _CF_RETRY_INTERVAL:
                    self.logger.info("最终页 Cloudflare 卡住，重试点击 Turnstile")
                    self._click_turnstile()
                    last_cf_click = time.monotonic()
                else:
                    self.logger.debug("最终页状态: %s", state)
            elif signin_attempts < 2 and self._eval_safe(js.HAS_SIGNIN_FORM):
                signin_attempts += 1
                self.logger.info("已落到登录页，用注册账密自动登录（第 %d 次）", signin_attempts)
                self._sign_in(email, password)
                time.sleep(2.0)
            elif not nudged and now - started >= 8:
                nudged = True
                self.logger.info("会话仍为匿名，轻推一次 grok.com")
                try:
                    self._require_page().goto(
                        "https://grok.com/", wait_until="domcontentloaded", timeout=20_000
                    )
                except Exception as exc:
                    self.logger.debug("跳转 grok.com 失败: %s", exc)

            time.sleep(0.4)

        raise SignUpError(
            f"等待 sso cookie 超时（{self.sso_timeout:.0f}s），多为登录链被打断或未真正建号。"
            f" url={self.current_url[:120]} cookies={sorted(seen_names)}"
        )

    # ---- 内部工具 ----

    def _require_page(self):
        if self._page is None:
            raise SignUpError("浏览器尚未启动")
        return self._page

    def _human(self) -> HumanInput:
        if self._human_input is None:
            self._human_input = HumanInput(
                PlaywrightBackend(self._require_page()), logger=self.logger
            )
        return self._human_input

    def _eval(self, script: str, arg=None):
        page = self._require_page()
        return page.evaluate(script, arg) if arg is not None else page.evaluate(script)

    def _eval_safe(self, script: str, arg=None):
        try:
            return self._eval(script, arg)
        except Exception as exc:
            self.logger.debug("执行页面脚本失败: %s", exc)
            return None

    def _locate(self, script: str, arg: Any = None) -> tuple[Any, str, str]:
        """执行 ``FIND_*`` 脚本，返回 ``(元素句柄|None, 文案, 状态)``。"""
        page = self._require_page()
        handle = None
        try:
            handle = (
                page.evaluate_handle(script, arg)
                if arg is not None
                else page.evaluate_handle(script)
            )
            return (
                handle.get_property("node").as_element(),
                str(handle.get_property("text").json_value() or ""),
                str(handle.get_property("state").json_value() or ""),
            )
        except Exception as exc:
            self.logger.debug("定位元素失败: %s", exc)
            return None, "", "error"
        finally:
            if handle is not None:
                try:
                    handle.dispose()
                except Exception:
                    pass

    def _locate_fields(
        self, script: str, names: tuple[str, ...]
    ) -> tuple[dict[str, Any], str]:
        """执行返回多个字段的 ``FIND_*`` 脚本，返回 ``({名称: 句柄|None}, 状态)``。"""
        page = self._require_page()
        handle = None
        try:
            handle = page.evaluate_handle(script)
            fields = {
                name: handle.get_property(name).as_element() for name in names
            }
            return fields, str(handle.get_property("state").json_value() or "")
        except Exception as exc:
            self.logger.debug("定位字段组失败: %s", exc)
            return {name: None for name in names}, "error"
        finally:
            if handle is not None:
                try:
                    handle.dispose()
                except Exception:
                    pass

    def _wait_true(self, script: str, timeout: float, *, also: str | None = None) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._eval_safe(script) or (also and self._eval_safe(also)):
                return True
            time.sleep(0.45)
        return bool(self._eval_safe(script)) or bool(also and self._eval_safe(also))

    def _dismiss_cookie_consent(self) -> None:
        node, text, _ = self._locate(js.FIND_COOKIE_DISMISS)
        if node is None:
            return
        self._human().click(node)
        self.logger.info("已关闭 Cookie 同意横幅: %s", text)
        time.sleep(1.0)

    def _click_email_entry(self) -> bool:
        node, text, _ = self._locate(js.FIND_EMAIL_ENTRY)
        if node is None:
            return False
        self._human().click(node)
        self.logger.info("已点击「使用邮箱注册」: %s", text[:40])
        time.sleep(0.8)
        return True

    def _sign_in(self, email: str, password: str) -> None:
        """在登录页用注册账密登录（注册链被打断时的兜底）。"""
        fields, state = self._locate_fields(
            js.FIND_SIGNIN_FIELDS, ("email", "secret", "button")
        )
        secret = fields.get("secret")
        if secret is None:
            self.logger.debug("登录表单未就绪: %s", state)
            return
        human = self._human()
        if fields.get("email") is not None and state != "email-filled":
            human.type_text(fields["email"], email)
            human.pause(0.3, 0.8)
        human.type_text(secret, password)
        if fields.get("button") is not None:
            human.pause(0.3, 0.8)
            human.click(fields["button"])

    def _reload_signup(self) -> None:
        page = self._require_page()
        try:
            page.goto(self.signup_url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as exc:
            self.logger.warning("重开注册页失败: %s", exc)
            return
        self._human().reset_mouse()
        time.sleep(1.2)
        self._dismiss_cookie_consent()
        self._wait_true(js.SHELL_READY, 8.0, also=js.HAS_EMAIL_FORM)

    @staticmethod
    def _should_click_turnstile(waiting_since: float, last_click: float, now: float) -> bool:
        if last_click <= 0:
            return now - waiting_since >= _CF_FIRST_RETRY_AFTER
        return now - last_click >= _CF_RETRY_INTERVAL

    def _read_sso_cookie(self) -> tuple[str, set[str]]:
        """读 sso cookie；少数情况下只有 sso-rw，可退而求其次。"""
        try:
            cookies = self._context.cookies() or []
        except Exception as exc:
            self.logger.debug("读取 cookie 失败: %s", exc)
            return "", set()
        names: set[str] = set()
        sso = sso_rw = ""
        for item in cookies:
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "").strip()
            if name:
                names.add(name)
            if name == "sso" and value and not sso:
                sso = value
            elif name == "sso-rw" and value and not sso_rw:
                sso_rw = value
        return sso or sso_rw, names

    def _click_turnstile(self) -> None:
        """坐标点击 Turnstile 复选框（iframe 左侧 24px 垂直居中）。

        新版 Turnstile iframe 内没有 checkbox DOM 节点（canvas/overlay 渲染），
        DOM 点击不可靠，只能按坐标点。双策略：先在 frame 内点 body，失败再退到
        page 级用 iframe 的 bounding box 算绝对坐标。
        """
        page = self._require_page()
        frame = next(
            (
                f for f in page.frames
                if "challenges.cloudflare.com" in str(f.url or "")
                or "turnstile" in str(f.url or "").lower()
            ),
            None,
        )
        if frame is not None:
            try:
                box = frame.evaluate(
                    "() => { const b = document.body; if (!b) return null;"
                    " const r = b.getBoundingClientRect();"
                    " return {w: r.width, h: r.height}; }"
                )
                if box and box.get("w", 0) > 0:
                    frame.locator("body").click(
                        position={"x": 24.0, "y": float(box["h"]) / 2}, timeout=3000
                    )
                    return
            except Exception as exc:
                self.logger.debug("frame 内点击 Turnstile 失败: %s", exc)
        try:
            element = page.query_selector(
                'iframe[src*="challenges.cloudflare.com"], iframe[src*="turnstile"]'
            )
            box = element.bounding_box() if element else None
            if box and box["width"] > 0:
                self._human().click_point(
                    box["x"] + 24.0, box["y"] + box["height"] / 2
                )
        except Exception as exc:
            self.logger.debug("page 级点击 Turnstile 失败: %s", exc)


def _camoufox_proxy(proxy_str: str) -> dict:
    """把代理 URL 转成 Playwright 的 proxy dict。"""
    parsed = urlparse(proxy_str)
    server = (
        f"{parsed.scheme}://{parsed.hostname}"
        if parsed.scheme and parsed.hostname
        else proxy_str
    )
    if parsed.port:
        server = f"{server.rstrip('/')}:{parsed.port}"
    result: dict = {"server": server}
    if parsed.username:
        result["username"] = parsed.username
    if parsed.password:
        result["password"] = parsed.password
    return result


__all__ = [
    "EmailRejectedError",
    "GrokSignUpBrowser",
    "SIGNUP_URL",
    "SignUpError",
    "TurnstileTimeoutError",
]
