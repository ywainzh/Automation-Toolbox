"""基于 Camoufox（反检测 Firefox）+ Playwright 的 Bitdeer 发码阶段。

与参考项目（ProxyScrape）的 camoufox_provider 同款过盾配置：
- ``humanize=True``：内置人类化鼠标移动；
- ``block_webrtc=True``：防 WebRTC 泄漏真实 IP；
- headed 模式：headless 指纹易被识别；
- Windows 下软化 GPU 要求防止渲染崩溃。

职责：打开注册页 → 填邮箱 → 点"发送验证码" → 用户在窗口内完成图标点选
→ 前端自行发出 ``POST /captcha``。脚本通过 response 事件确认该请求成功。
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from datetime import datetime
from pathlib import Path

from shared.browser.human_input import HumanInput, PlaywrightBackend
from shared.core.exit_check import log_exit
from shared.core.proxy import proxy_server_url
from apps.bitdeer.providers.captcha.icon_solver import (
    IconSolveError,
    IconSolveTimeout,
    LlmPermanentError,
)

SIGN_UP_URL = (
    "https://account.bitdeer.com/zh/sign_up"
    "?method=1&service=https%3A%2F%2Fwww.bitdeer.ai%2Fauth"
)

_EMAIL_SELECTOR = 'input[placeholder="请输入电子邮箱"]'
_SEND_BUTTON_TEXT = "发送验证码"


def _interactive_pause(logger: logging.Logger, hint: str = "") -> None:
    """调试用暂停；非交互环境（stdin 为 EOF）自动跳过，避免流程崩溃。"""
    if hint:
        logger.info("      %s（回车继续；非交互环境自动跳过）", hint)
    try:
        input()
    except EOFError:
        logger.info("      （非交互环境，自动继续）")


class SendCodeError(RuntimeError):
    """浏览器发码阶段失败或超时。"""


def _point_in_rect(px: float, py: float, rect: dict, padding: float = 2.0) -> bool:
    """判断 CSS 坐标是否落在验证码背景图内部，留出边缘安全距离。"""
    try:
        left, top = float(rect["x"]), float(rect["y"])
        right, bottom = left + float(rect["w"]), top + float(rect["h"])
    except (KeyError, TypeError, ValueError):
        return False
    if px <= 0 or py <= 0:
        return False
    return left + padding <= px <= right - padding and top + padding <= py <= bottom - padding


class BitdeerSignUpBrowser:
    """驱动 Camoufox 完成"填邮箱 + 图标点选 + 发送验证码"。"""

    def __init__(
        self,
        *,
        sign_up_url: str = SIGN_UP_URL,
        timeout: float = 180.0,
        window_size: str = "1280,900",
        auto_fill: bool = True,
        proxy: str = "",
        headless: bool = False,
        llm_api_base: str = "",
        llm_api_key: str = "",
        llm_model: str = "Qwen/Qwen3-VL-235B-A22B-Instruct",
        solve_timeout: float = 90.0,
        challenge_freshness_timeout: float = 70.0,
        cv_first: bool = False,
        llm_semaphore=None,
        debug_root: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.sign_up_url = sign_up_url
        self.timeout = float(timeout)
        parts = str(window_size).split(",")
        self.window_width = int(parts[0])
        self.window_height = int(parts[1]) if len(parts) > 1 else 900
        self.auto_fill = bool(auto_fill)
        self.headless = bool(headless)
        self.llm_api_base = llm_api_base
        self.llm_api_key = llm_api_key
        self.llm_model = llm_model
        self.solve_timeout = float(solve_timeout)
        if self.solve_timeout <= 0:
            raise ValueError("captcha.solve_timeout 必须大于 0 秒")
        self.challenge_freshness_timeout = float(challenge_freshness_timeout)
        if self.challenge_freshness_timeout <= 0:
            raise ValueError("captcha.challenge_freshness_timeout 必须大于 0 秒")
        self.cv_first = bool(cv_first)
        self.llm_semaphore = llm_semaphore
        self.debug_root = os.path.abspath(debug_root or os.path.join("logs", "debug", "single", "task_1"))
        self.logger = logger or logging.getLogger(__name__)

        # 带认证的代理经 pproxy 回环桥转发（Firefox 不兼容 user:pass@host）
        self._bridge = None
        self._proxy_url = ""
        raw = proxy_server_url(proxy or "") or ""
        if raw:
            if "@" in raw:
                from shared.core.proxy_bridge import AuthenticatedProxyBridge
                from shared.models.credential import ProxyCredential

                credential = ProxyCredential.from_url(raw)
                self._bridge = AuthenticatedProxyBridge(
                    credential, logger=self.logger
                ).start()
                self._proxy_url = self._bridge.url
            else:
                self._proxy_url = raw

        # 浏览器/页面生命周期：跨整个注册流程存活，便于注册后跳转抓 cookie
        self._camoufox = None
        self._browser = None
        self._context = None
        self._page = None
        self._captcha_result: dict = {}
        self._login_result: dict = {}
        self._debug_mode = not self.headless
        self._question_number = 0

    # ---- 生命周期 ----

    def __enter__(self) -> "BitdeerSignUpBrowser":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.stop()
        return False

    def start(self) -> None:
        """启动 Camoufox 浏览器并建立 context/page，注册事件监听。"""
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
            # humanize 传数字 = 单次鼠标移动耗时上限(秒)。较大的值会在
            # Camoufox 中偶发放大成几十秒轨迹，验证码会在此期间失效。
            "humanize": 0.4,
            "block_webrtc": True,
            "i_know_what_im_doing": True,
        }
        if os.name == "nt":
            opts["firefox_user_prefs"] = {
                "gfx.webrender.all": False,
                "gfx.webrender.software": True,
                "layers.acceleration.disabled": True,
                "media.hardware-video-decoding.enabled": False,
            }
        if self._proxy_url:
            opts["proxy"] = _build_camoufox_proxy(self._proxy_url)
        log_exit(self.logger, self._proxy_url)
        opts["window"] = (self.window_width, self.window_height)

        self._camoufox = Camoufox(**opts)
        try:
            self._browser = self._camoufox.__enter__()
            self._context = self._browser.new_context(
                viewport={"width": self.window_width, "height": self.window_height}
            )
            self._page = self._context.new_page()
        except BaseException:
            # 启动中途失败也要把 Camoufox 的 Playwright 会话收掉，否则同步 API
            # 事件循环残留，后续无法再次启动浏览器
            try:
                self._camoufox.__exit__(None, None, None)
            except Exception:
                pass
            self._camoufox = None
            self._browser = None
            raise

        self._captcha_result = {}
        self._login_result = {}
        page = self._page
        page.on("response", self._on_response)
        page.on("console", lambda msg: (
            self.logger.info("[console][%s] %s", msg.type, msg.text[:200])
            if msg.type in ("error", "warning") else None))
        page.on("pageerror", lambda err: (
            self.logger.warning("[pageerror] %s", str(err)[:200])))
        self.logger.info("浏览器已启动")

    def stop(self) -> None:
        """关闭浏览器与代理桥；幂等。"""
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
        if self._bridge is not None:
            try:
                self._bridge.stop()
            except Exception as exc:
                self.logger.warning("关闭代理桥失败: %s", exc)
            self._bridge = None
        self.logger.info("浏览器已关闭")

    @property
    def current_url(self) -> str:
        """当前页面 URL；浏览器未启动时返回空串。"""
        if self._page is None:
            return ""
        try:
            return self._page.url
        except Exception:
            return ""

    # ---- 对外 ----

    def _on_response(self, resp) -> None:
        """监听 /captcha 等关键响应，更新 self._captcha_result。"""
        try:
            u = resp.url
            from urllib.parse import urlsplit

            parsed = urlsplit(u)
            if (parsed.hostname == "www.bitdeer.ai"
                    and parsed.path == "/api/auth/v1/ListAPIKeys"):
                self._login_result["responded"] = True
                self._login_result["status"] = resp.status
                try:
                    login_body = resp.json()
                except Exception:
                    login_body = None
                if (200 <= resp.status < 300 and isinstance(login_body, dict)
                        and isinstance(login_body.get("keys"), list)):
                    self._login_result["ok"] = True
                    self._login_result.pop("err", None)
                    self.logger.info(
                        "[登录] 页面会话探针 ListAPIKeys -> HTTP %s（有效）",
                        resp.status,
                    )
                else:
                    self._login_result["err"] = (
                        f"ListAPIKeys HTTP {resp.status} 或响应结构无效"
                    )
            if "geeTestForm" in u or "/captcha" in u:
                try:
                    body = resp.json()
                    self.logger.info(
                        "[网络] %s -> HTTP %s code=%s msg=%s",
                        ("geeTestForm" if "geeTestForm" in u else "captcha"),
                        resp.status, body.get("code"), str(body.get("msg") or "")[:80],
                    )
                except Exception:
                    self.logger.info("[网络] %s -> HTTP %s（非JSON）",
                                     u[:90], resp.status)
            if "/captcha" not in u:
                return
            body = resp.json()
        except Exception:
            return
        code = body.get("code")
        self._captcha_result["responded_at"] = time.monotonic()
        self._captcha_result["code"] = code
        if code == 2000:
            self._captcha_result["ok"] = True
        elif self._captcha_result.get("err") is None and not self._captcha_result.get("ok"):
            if code in [2538, 2544]:
                self._captcha_result["err"] = f"人机验证失败 code={code} msg={body.get('msg')}"
                self.logger.warning("[网络] 当前验证码题目未通过，将刷新重试: code=%s", code)
            else:
                self._captcha_result["err"] = f"code={code} msg={body.get('msg')}"

    def send_code(self, *, email: str) -> list[dict]:
        """完成发码阶段；成功后返回当前浏览器的全部 cookies，失败抛 SendCodeError。"""
        if self._page is None:
            raise SendCodeError("浏览器未启动（请先进入 with self.browser 上下文）")
        page = self._page
        loaded = None
        try:
            loaded = page.goto(
                self.sign_up_url,
                timeout=min(60_000, int(self.timeout * 1000)),
                wait_until="domcontentloaded",
            )
        except Exception as exc:
            # 导航超时时页面可能已实际落地，用 URL 确认再决定成败
            if "account.bitdeer" not in self.current_url:
                raise SendCodeError(f"注册页加载失败: {str(exc)[:120]}")
            self.logger.warning("注册页 goto 超时但已在注册页: %s", self.current_url)
        if loaded is None:
            raise SendCodeError("注册页加载失败")

        filled = False
        if self.auto_fill:
            filled = self._fill_and_send(page, email)
        if not filled:
            self.logger.info(
                "请在窗口中手动输入 %s、点击发送验证码并完成图标点选", email
            )

        # 等待验证码弹窗出现。间歇性 CORS/连接抖动会让初次 geeTestForm 失败、
        # 前端 initGeetest 不触发 → 弹窗不渲染，且同页重发救不回。长等超时后
        # 改为整页 reload + 重填重发（全新导航大概率重新拿到 code:2000）。
        self.logger.info("等待验证码弹窗出现...")
        captcha_appeared = self._wait_for_widget(page, 20)
        reload_count = 0
        max_reload = 3
        while not captcha_appeared and reload_count < max_reload:
            reload_count += 1
            self.logger.warning(
                "[求解器] 弹窗 %ds 未出现，第 %d/%d 次 reload 重填重发...",
                20, reload_count, max_reload)
            self._shot(page, f"before_reload_{reload_count}")
            try:
                page.reload(wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                self.logger.warning("[求解器] reload 失败: %s", exc)
            time.sleep(1.5)  # 让连接/风控平复
            if self.auto_fill:
                self._fill_and_send(page, email)
            captcha_appeared = self._wait_for_widget(page, 15)
        if not captcha_appeared:
            raise SendCodeError(
                f"验证码弹窗长时间未出现（已 reload {reload_count} 次）")

        # 自动求解图标点选；/captcha 失败则刷新重试
        self._solve_loop(page, email=email)
        self.logger.info("验证码已发送至 %s", email)

        # 调试模式下截图
        if self._debug_mode:
            self._shot(page, "captcha_sent")
        # 原此处有"按回车继续"调试暂停，已移除：headed 模式也应全自动，
        # 截图即可满足观察需求，不再阻塞流程。

        return self._context.cookies()

    def complete_login(self, *, service_ticket: str, timeout: float = 30.0) -> list[dict]:
        """用注册换取的 service ticket 跳转 www.bitdeer.ai，等会话落库后返回全部 cookies。

        成功链路必须从 /auth 的 307 落到 /zh/model/apikeys，并由页面自身成功
        调用 ListAPIKeys。HAR 的 Cookie 字段已脱敏，不能依赖固定 cookie 名称；
        使用页面 API 探针确认服务端已识别登录态后再把 cookies 交给 WwwApiClient。
        """
        if self._page is None:
            raise SendCodeError("浏览器未启动，无法完成登录跳转")
        page = self._page
        from urllib.parse import quote, urlsplit

        auth_url = f"https://www.bitdeer.ai/auth?service_ticket={quote(service_ticket, safe='')}"
        self._login_result = {}
        started_at = time.monotonic()
        self.logger.info("[登录] 使用 service ticket 跳转 www.bitdeer.ai/auth")
        goto_timeout_ms = min(30_000, max(1, int(timeout * 1000)))
        try:
            page.goto(
                auth_url,
                timeout=goto_timeout_ms,
                wait_until="commit",
            )
        except Exception:
            self.logger.warning(
                "[登录] goto 未在 %.0fs 内完成（异常详情已隐藏，避免泄露票据）",
                goto_timeout_ms / 1000,
            )

        # 地址栏进入 /auth 不代表旧注册页文档已被替换。泵送 Playwright 事件，
        # 直到最终路径和页面自己的鉴权 API 同时成功。
        deadline = started_at + max(float(timeout), 0.1)
        landed = False
        recovery_attempted = False
        target_path = "/zh/model/apikeys"
        while time.monotonic() < deadline:
            try:
                current = urlsplit(page.url)
                landed = (
                    current.hostname == "www.bitdeer.ai"
                    and current.path.rstrip("/") == target_path
                )
                if landed and self._login_result.get("ok"):
                    break

                # 新版 /auth 偶尔把已认证的新账号送到 /en，而不是 HAR 中的
                # /zh/model/apikeys。只在认证 Cookie 已出现时做一次受控恢复。
                if (not recovery_attempted and current.hostname == "www.bitdeer.ai"
                        and current.path not in ("", "/auth") and not landed):
                    cookie_names = {
                        str(cookie.get("name") or "")
                        for cookie in self._context.cookies()
                    }
                    if cookie_names.intersection({"User-Token-V1", "SESSION"}):
                        recovery_attempted = True
                        remaining_ms = max(
                            1, int((deadline - time.monotonic()) * 1000)
                        )
                        self.logger.info(
                            "[登录] 已取得认证 cookie，执行一次 API key 页恢复导航"
                        )
                        try:
                            page.goto(
                                "https://www.bitdeer.ai" + target_path,
                                timeout=min(15_000, remaining_ms),
                                wait_until="commit",
                            )
                        except Exception:
                            self.logger.warning(
                                "[登录] 恢复导航未按时完成，继续等待页面会话探针"
                            )
                        continue
            except Exception:
                pass
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            try:
                page.wait_for_timeout(min(250, remaining_ms))
            except Exception:
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        try:
            parsed_url = urlsplit(self.current_url)
            safe_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}"
        except Exception:
            parsed_url = None
            safe_url = "<unavailable>"
        self.logger.info("[登录] 当前页面: %s", safe_url)

        cookies = self._context.cookies()
        www_cookie_names = sorted({
            str(cookie.get("name") or "")
            for cookie in cookies
            if str(cookie.get("domain") or "").lstrip(".").endswith("bitdeer.ai")
            and cookie.get("name")
        })
        login_ok = bool(landed and self._login_result.get("ok") and www_cookie_names)
        self._write_login_decision({
            "status": "passed" if login_ok else "failed",
            "failure_type": None if login_ok else "session_not_established",
            "final_path": parsed_url.path if parsed_url is not None else "",
            "page_probe_status": self._login_result.get("status"),
            "page_probe_ok": bool(self._login_result.get("ok")),
            "recovery_attempted": recovery_attempted,
            "cookie_names": www_cookie_names,
            "elapsed_seconds": round(time.monotonic() - started_at, 3),
        })
        self.logger.info(
            "[登录] 最终页=%s，会话探针=%s，www cookies=%d",
            landed, bool(self._login_result.get("ok")), len(www_cookie_names),
        )
        if self._debug_mode:
            self._shot(page, "after_login")
        if not login_ok:
            raise SendCodeError(
                "登录会话未建立：未同时确认最终页面、ListAPIKeys 探针和 www cookie"
            )
        return cookies

    def _write_login_decision(self, data: dict) -> None:
        """持久化脱敏后的登录诊断，便于区分导航与会话失败。"""
        try:
            root = Path(self.debug_root)
            root.mkdir(parents=True, exist_ok=True)
            (root / "login_decision.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            self.logger.warning("[登录] 写入诊断失败: %s", exc)

    # ---- 图标点选自动求解 ----

    # 按可见实例选择。页面偶尔同时保留旧的隐藏 widget，
    # 不能再用 all.find() 取第一个节点。
    _WIDGET_JS = r"""(() => {
      const all = [];
      const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
          all.push(el);
          if (el.shadowRoot) walk(el.shadowRoot);
        }
      };
      walk(document);
      const visible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width >= 50 && r.height >= 50 && r.right > 0 && r.bottom > 0 &&
          r.left < innerWidth && r.top < innerHeight && s.display !== 'none' &&
          s.visibility !== 'hidden' && s.opacity !== '0';
      };
      const roots = all.filter(e => (e.className + '').includes('geetest_box'));
      const candidates = [];
      for (const box of roots) {
        const inside = [box];
        const collect = (root) => {
          for (const el of root.querySelectorAll('*')) {
            inside.push(el);
            if (el.shadowRoot) collect(el.shadowRoot);
          }
        };
        collect(box);
        const bgEl = inside.filter(e => (e.className + '').includes('geetest_bg') && visible(e))
          .sort((a, b) => {
            const ar = a.getBoundingClientRect(), br = b.getBoundingClientRect();
            return (br.width * br.height) - (ar.width * ar.height);
          })[0];
        const prompts = inside.filter(e => e.tagName === 'IMG' &&
          (e.src || '').includes('static.geetest.com') && !e.src.includes('/click.png') &&
          (() => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })())
          .map(el => ({src: el.src, x: el.getBoundingClientRect().x}));
        prompts.sort((a, b) => a.x - b.x);
        if (!bgEl || !prompts.length) continue;
        const r = bgEl.getBoundingClientRect();
        const m = getComputedStyle(bgEl).backgroundImage.match(/url\(["']?([^"')]+)["']?\)/);
        candidates.push({bgUrl: m ? m[1] : null, prompts: prompts.map(p => p.src),
          bg: {x: r.x, y: r.y, w: r.width, h: r.height}, area: r.width * r.height});
      }
      candidates.sort((a, b) => b.area - a.area);
      const chosen = candidates[0];
      if (!chosen || !chosen.bgUrl) {
        return {debug: roots.length ? 'no visible widget' : 'no box',
          widgetCount: roots.length, candidateCount: candidates.length,
          scanned: all.length, candidates: candidates.map(c => c.bg)};
      }
      return {widgetCount: roots.length, candidateCount: candidates.length,
        candidates: candidates.map(c => c.bg), bgUrl: chosen.bgUrl,
        prompts: chosen.prompts, bg: chosen.bg};
    })()"""

    _CLICK_STATE_JS = r"""(() => {
      const all = [];
      const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
          all.push(el);
          if (el.shadowRoot) walk(el.shadowRoot);
        }
      };
      walk(document);
      const marked = all.filter(e => {
        const c = (e.className + '').toLowerCase();
        return /geetest[^ ]*(selected|active|checked|clicked)/.test(c) ||
          /geetest[^ ]*item[^ ]*(selected|active|checked|clicked)/.test(c);
      });
      return {count: marked.length, observed: marked.length > 0};
    })()"""

    _CONFIRM_BUTTON_JS = r"""(target => {
      const all = [];
      const walk = (root) => {
        for (const el of root.querySelectorAll('*')) {
          all.push(el);
          if (el.shadowRoot) walk(el.shadowRoot);
        }
      };
      walk(document);
      const visible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 1 && r.height > 1 && r.right > 0 && r.bottom > 0 &&
          r.left < innerWidth && r.top < innerHeight && s.display !== 'none' &&
          s.visibility !== 'hidden' && s.opacity !== '0';
      };
      const words = ['确定', '确认', '提交', 'verify', 'submit'];
      const classes = ['geetest_submit', 'geetest_commit', 'confirm',
        'submit', 'verify', 'finish'];
      const tx = Number(target && target.x), ty = Number(target && target.y);
      const tw = Number(target && target.w), th = Number(target && target.h);
      if (![tx, ty, tw, th].every(Number.isFinite) || tw < 50 || th < 50) return null;
      const tcx = tx + tw / 2, tcy = ty + th / 2;
      const candidates = all.filter(el => {
        if (!visible(el)) return false;
        const text = ((el.textContent || el.value || '') + '').trim().toLowerCase();
        const cls = ((el.className || '') + '').toLowerCase();
        const buttonLike = el.matches && el.matches(
          'button,input[type="button"],input[type="submit"],[role="button"]');
        return classes.some(x => cls.includes(x)) ||
          (buttonLike && words.some(x => text.includes(x)));
      }).map(el => {
        const r = el.getBoundingClientRect();
        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
        return {x: cx, y: cy, w: r.width, h: r.height,
          distance: Math.hypot(cx - tcx, cy - tcy),
          text: ((el.textContent || el.value || '') + '').trim().slice(0, 30)};
      }).filter(item => item.distance <= Math.max(tw, th) * 2 + 120)
        .sort((a, b) => a.distance - b.distance);
      return candidates[0] || null;
    })"""

    @staticmethod
    def _captcha_widget_ready(data) -> bool:
        """GeeTest 弹窗是否已就绪（背景图 + 提示图标齐全）。"""
        return bool(
            data and data.get("bgUrl") and data.get("prompts")
        )

    def _wait_for_widget(self, page, seconds: float) -> bool:
        """逐秒轮询 GeeTest 弹窗是否就绪；返回是否出现。"""
        wait_start = time.monotonic()
        while time.monotonic() - wait_start < seconds:
            try:
                data = page.evaluate(self._WIDGET_JS)
            except Exception:
                data = None
            if self._captcha_widget_ready(data):
                return True
            # 记录 JS 返回的 debug 信息，便于诊断"弹窗未出现"盲猜
            if data and (time.monotonic() - wait_start) % 5 < 1.1:
                self.logger.warning(
                    "[调试] 验证码弹窗检测: debug=%s prompts=%s candidates=%s widgets=%s scanned=%s",
                    data.get("debug"), data.get("prompts"),
                    data.get("candidateCount"), data.get("widgetCount"), data.get("scanned"),
                )
                self._shot(page, "widget_debug")
            time.sleep(1.0)
        return False

    @staticmethod
    def _widget_signature(data: dict | None) -> tuple | None:
        if not BitdeerSignUpBrowser._captcha_widget_ready(data):
            return None
        bg = data.get("bg") or {}
        try:
            rect = tuple(round(float(bg[k]), 1) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            return None
        return (str(data.get("bgUrl")), tuple(data.get("prompts") or ()), rect)

    @staticmethod
    def _widget_signatures_match(left: tuple | None, right: tuple | None) -> bool:
        if left is None or right is None or left[:2] != right[:2]:
            return False
        return all(abs(a - b) <= 0.75 for a, b in zip(left[2], right[2]))

    def _wait_for_stable_widget_data(self, page, deadline: float) -> dict | None:
        """等待同一题的 URL、提示图与 rect 连续两次保持稳定。"""
        previous = None
        while time.monotonic() < deadline:
            try:
                data = page.evaluate(self._WIDGET_JS)
            except Exception:
                data = None
            signature = self._widget_signature(data)
            if self._widget_signatures_match(signature, previous):
                return data
            previous = signature
            time.sleep(min(0.35, max(0.0, deadline - time.monotonic())))
        return None

    def _find_confirm_button(self, page, bg: dict) -> dict | None:
        try:
            result = page.evaluate(self._CONFIRM_BUTTON_JS, bg)
        except Exception as exc:
            self.logger.warning("[求解器] 查找确认按钮失败: %s", exc)
            return None
        if not isinstance(result, dict):
            return None
        if not _point_in_rect(result.get("x", 0), result.get("y", 0), {
            "x": 0, "y": 0, "w": self.window_width, "h": self.window_height,
        }, padding=0):
            return None
        if float(result.get("w") or 0) <= 1 or float(result.get("h") or 0) <= 1:
            return None
        return result

    def _submit_and_wait(
        self, page, bg: dict, deadline: float, *, retry_after: float = 4.0
    ) -> tuple[dict | None, int]:
        """提交当前题并等待 `/captcha`；确认按钮最多点击两次。"""
        confirm_rect = self._find_confirm_button(page, bg)
        confirm_clicks = 0
        if confirm_rect is not None:
            self.logger.info(
                "[求解器] 找到确认按钮“%s” @ (%.0f,%.0f)，点击提交",
                confirm_rect.get("text") or "", confirm_rect["x"], confirm_rect["y"],
            )
            page.mouse.click(confirm_rect["x"], confirm_rect["y"])
            confirm_clicks = 1
        else:
            self.logger.debug("[求解器] 未找到当前实例的确认按钮，等待自动提交")

        retry_at = min(deadline, time.monotonic() + max(0.0, retry_after))
        retried_confirm = False
        while time.monotonic() < deadline and not (
            self._captcha_result.get("ok") or self._captcha_result.get("err")
        ):
            if (confirm_clicks and not retried_confirm
                    and time.monotonic() >= retry_at):
                retry_rect = self._find_confirm_button(page, bg)
                retried_confirm = True
                if retry_rect is not None:
                    page.mouse.click(retry_rect["x"], retry_rect["y"])
                    confirm_clicks += 1
                    self.logger.warning("[求解器] 首次确认未提交，已执行唯一一次确认重试")
            delay = min(0.05, max(0.0, deadline - time.monotonic()))
            if delay <= 0:
                continue
            try:
                # Playwright 同步事件需要由 Playwright 调用泵送；纯 time.sleep
                # 会把已经到达的 response 延迟到下一次 page 调用后才分发。
                page.wait_for_timeout(max(1, int(delay * 1000)))
            except Exception:
                time.sleep(delay)
        return confirm_rect, confirm_clicks

    def _solve_loop(self, page, max_attempts: int = 12, email: str = "") -> None:
        """等弹窗出现 → 本地识别 → 按序点击 → 确认 /captcha 结果。"""
        from apps.bitdeer.providers.captcha.icon_solver import download_image, locate_icons

        outer_deadline = time.monotonic() + self.timeout
        solve_deadline: float | None = None
        solve_started_at: float | None = None
        attempt = 0
        n_log = 0
        max_attempts = max(1, int(max_attempts))
        self._no_widget_seconds = 0.0
        last_widget_seen = time.monotonic()
        refresh_before_clicks = False
        last_question_dir = ""
        while time.monotonic() < outer_deadline:
            if solve_deadline is not None and time.monotonic() >= solve_deadline:
                elapsed = time.monotonic() - (solve_started_at or time.monotonic())
                raise SendCodeError(f"解题超时（{elapsed:.1f}s，上限 {self.solve_timeout:.0f}s）")
            # /captcha 已成功则结束；当前题被服务端拒绝时在同一浏览器内换题。
            if self._captcha_result.get("ok"):
                if last_question_dir:
                    self._update_decision(last_question_dir, {
                        "status": "passed", "failure_type": None,
                        "captcha_response_code": self._captcha_result.get("code"),
                        "solve_elapsed_seconds": round(
                            time.monotonic() - solve_started_at, 3
                        ) if solve_started_at is not None else None,
                    })
                return
            if err := self._captcha_result.get("err"):
                response_code = self._captcha_result.get("code")
                if last_question_dir:
                    self._update_decision(last_question_dir, {
                        "status": "failed", "failure_type": "server_rejected",
                        "captcha_response_code": response_code,
                    })
                if response_code in (2538, 2544):
                    active_deadline = solve_deadline or outer_deadline
                    if time.monotonic() >= active_deadline:
                        raise SendCodeError(
                            f"解题超时（上限 {self.solve_timeout:.0f}s）"
                        )
                    self.logger.warning(
                        "[求解器] 服务端拒绝当前题（code=%s，第 %d/%d 次），刷新后继续",
                        response_code, attempt, max_attempts,
                    )
                    self._refresh_captcha(page)
                    last_widget_seen = time.monotonic()
                    continue
                raise SendCodeError(f"/captcha 返回业务错误 {err}")

            try:
                data = page.evaluate(self._WIDGET_JS)
            except Exception:
                data = None
            if not data or not data.get("bgUrl") or not data.get("prompts"):
                # 弹窗消失且还没成功：geetest4 点错会自动换题，换题瞬间截不到 widget；
                # 容忍 10s 消失期，超过才认为是真异常、重发验证码
                if time.monotonic() - last_widget_seen < 10:
                    time.sleep(0.5)
                    continue
                # 识别环节连续失败或被 geetest 连续判错 → 弹窗可能仍挂着但已"锁死"，
                # 换题目救不回来，重发验证码拿全新的一题
                if refresh_before_clicks:
                    refresh_before_clicks = False
                    self.logger.warning(
                        "[求解器] 连续识别失败/判错但弹窗仍在，重发验证码换新题")
                if attempt == 0 and n_log < 3:
                    n_log += 1
                    self.logger.info("[求解器] 等待弹窗... widget=%s",
                                     str(data)[:260])
                # 弹窗 20s 未出现且无 /captcha 响应 → 说明 initGeetest 失败 / 弹窗锁死。
                # 同页重复点发送按钮救不回来（前端已放弃初始化，按钮进 60s 倒计时），
                # 正确做法是整页 reload + 重填重发，让全新导航重新初始化 GeeTest。
                self._no_widget_seconds += 1.5
                if self._no_widget_seconds >= 20:
                    self._no_widget_seconds = 0.0
                    active_deadline = solve_deadline or outer_deadline
                    remaining = active_deadline - time.monotonic()
                    if remaining <= 0:
                        kind = "解题" if solve_deadline is not None else "等待验证码弹窗"
                        raise SendCodeError(f"{kind}超时")
                    if email:
                        self.logger.warning(
                            "[求解器] 弹窗 20s 未出现，reload 重填重发（用新导航救回 GeeTest）")
                        self._shot(page, "before_reload_no_widget")
                        try:
                            page.reload(
                                wait_until="domcontentloaded",
                                timeout=max(1, int(min(60.0, remaining) * 1000)),
                            )
                        except Exception as exc:
                            self.logger.warning("[求解器] reload 失败: %s", exc)
                        time.sleep(1.5)
                        self._fill_and_send(page, email)
                        # reload 后弹窗状态重置，重新从等弹窗开始
                        last_widget_seen = time.monotonic()
                        continue
                    # 无 email（人工/回退场景）时才退化为原「点发送按钮」
                    try:
                        btn = page.locator(f"button:has-text({_SEND_BUTTON_TEXT!r})").first
                        visible = btn.is_visible()
                        self.logger.info("[求解器] 20s 弹窗未出现，重试点击发送按钮 (visible=%s)", visible)
                        if visible:
                            btn.click(timeout=5_000)
                            self.logger.info("[求解器] 已重新点击发送验证码")
                    except Exception as exc:
                        self.logger.warning("[求解器] 重试点击失败: %s", exc)
                    self._shot(page, "no_widget")
                time.sleep(1.5)
                continue

            if solve_started_at is None:
                solve_started_at = time.monotonic()
                solve_deadline = solve_started_at + self.solve_timeout
                self.logger.info(
                    "[求解器] 首次取得有效题目，解题绝对预算 %.0fs",
                    self.solve_timeout,
                )
            stable_deadline = min(outer_deadline, solve_deadline)
            stable_data = self._wait_for_stable_widget_data(page, stable_deadline)
            if stable_data is None:
                raise SendCodeError(f"解题超时：验证码画面未能稳定（上限 {self.solve_timeout:.0f}s）")
            data = stable_data
            last_widget_seen = time.monotonic()
            if refresh_before_clicks:
                # 练题上限：上一题点击后 12s 无 /captcha 响应 = geetest 已判错。
                # 继续在新题上一遍遍练手只会让风控评分越来越糟，重发验证码拿全新题目。
                refresh_before_clicks = False
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
                self.logger.warning("[求解器] 上一题已判错，重发验证码换新题")
                self._resend_code(page)
                continue
            prompt_urls = [str(u) for u in data.get("prompts", [])]
            bg = data["bg"]
            self._question_number += 1
            question_dir = os.path.join(
                self.debug_root, f"question_{self._question_number}"
            )
            last_question_dir = question_dir
            os.makedirs(question_dir, exist_ok=True)
            if self._debug_mode:
                self._widget_shot(page, question_dir, bg)
            # bg rect 校验：弹窗刚弹出/动画中 getBoundingClientRect 会暂为 0，
            # 此时点击坐标会算成 (0,0)。等待 0.8s 重取同一弹窗的 rect（最多 3 次），
            # 仍为 0 才刷新换题。绝不点击 (0,0)。
            for _rect_try in range(3):
                bg_w = float(bg.get("w") or 0)
                bg_h = float(bg.get("h") or 0)
                if bg_w >= 50 and bg_h >= 50:
                    break
                self.logger.warning(
                    "[求解器] bg rect 异常(w=%.0f,h=%.0f)，等 0.8s 重取（第 %d/3 次）",
                    bg_w, bg_h, _rect_try + 1)
                remaining = solve_deadline - time.monotonic()
                if remaining <= 0:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
                time.sleep(min(0.8, remaining))
                try:
                    data = page.evaluate(self._WIDGET_JS)
                except Exception:
                    pass
                if not data or not data.get("bgUrl") or not data.get("prompts"):
                    break
                bg = data["bg"]
                prompt_urls = [str(u) for u in data.get("prompts", [])]
            bg_w = float(bg.get("w") or 0)
            bg_h = float(bg.get("h") or 0)
            self.logger.info(
                "[求解器] 弹窗已出现：%d 个提示图标，bg rect (x=%s,y=%s,w=%.0f,h=%.0f)，开始本地识别（第 %d 次）",
                len(prompt_urls), bg.get("x"), bg.get("y"), bg_w, bg_h, attempt + 1,
            )
            if bg_w < 50 or bg_h < 50:
                self.logger.warning(
                    "[求解器] bg rect 持续异常(w=%.0f,h=%.0f)，刷新换题",
                    bg_w, bg_h)
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
                self._refresh_captcha(page)
                continue
            try:
                remaining = solve_deadline - time.monotonic()
                if remaining <= 0:
                    raise IconSolveTimeout("解题超时：下载背景图前预算已耗尽")
                bg_bytes = download_image(data["bgUrl"], timeout=min(10.0, remaining))
                prompts = []
                for i, u in enumerate(prompt_urls):
                    remaining = solve_deadline - time.monotonic()
                    if remaining <= 0:
                        raise IconSolveTimeout("解题超时：下载提示图前预算已耗尽")
                    prompts.append((
                        download_image(u, timeout=min(10.0, remaining)),
                        f"prompt_{i}",
                    ))
                points = locate_icons(
                    bg_bytes=bg_bytes, prompt_imgs=prompts, logger=self.logger,
                    llm_api_base=self.llm_api_base,
                    llm_api_key=self.llm_api_key,
                    llm_model=self.llm_model,
                    deadline=solve_deadline,
                    freshness_deadline=min(
                        solve_deadline,
                        solve_started_at + self.challenge_freshness_timeout,
                    ),
                    llm_semaphore=self.llm_semaphore,
                    cv_first=self.cv_first,
                    debug_dir=question_dir,
                )
            except IconSolveTimeout as exc:
                self._update_decision(question_dir, {
                    "status": "failed", "failure_type": "solve_timeout",
                    "error": str(exc),
                })
                raise SendCodeError(str(exc)) from exc
            except LlmPermanentError as exc:
                self._update_decision(question_dir, {
                    "status": "failed", "failure_type": "llm_configuration",
                    "error": str(exc),
                })
                raise SendCodeError(str(exc)) from exc
            except IconSolveError as exc:
                # 对于识别不一致等特定错误，立即刷新
                self.logger.warning("[求解器] 识别异常，刷新验证码: %s", exc)
                failure_type = (
                    "challenge_stale_before_tiebreak"
                    if "题目新鲜度不足" in str(exc)
                    else "low_confidence"
                )
                self._update_decision(question_dir, {
                    "status": "failed", "failure_type": failure_type,
                    "error": str(exc),
                })
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）") from exc
                self._refresh_captcha(page)
                continue
            except Exception as exc:
                self.logger.warning("[求解器] 识别失败: %s", exc)
                self._update_decision(question_dir, {
                    "status": "failed", "failure_type": "model_call_failed",
                    "error": str(exc)[:300],
                })
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）") from exc
                self._refresh_captcha(page)
                continue

            # 主图坐标 → 页面坐标 → 依次点击（人类化移动 + 去重校验 + 加大间隔）
            # 注意 Camoufox humanize=True 已内置人类化轨迹，mouse.move 不要传 steps，
            # 否则 humanize 引擎会把 steps 当作大量微步放大成超长轨迹，鼠标"转圈"。
            clicked_pts: list[tuple[float, float]] = []
            dup_in_click = False
            after_state: dict = {}
            current_bg = bg
            # 识别成功后清除上一题残留状态；本题的 /captcha 响应只由本轮点击产生。
            if not self._reset_captcha_result():
                continue
            t_click0 = time.monotonic()
            for ci, (cx, cy) in enumerate(points):
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
                # 动画/窗口缩放可能改变 rect，每次点击前重新读取可见 widget。
                try:
                    current = page.evaluate(self._WIDGET_JS)
                except Exception:
                    current = None
                current_bg = (current or {}).get("bg") or bg
                cur_w = float(current_bg.get("w") or 0)
                cur_h = float(current_bg.get("h") or 0)
                if cur_w < 50 or cur_h < 50:
                    self.logger.warning("[求解器] 点击前 widget rect 无效: %s", current_bg)
                    dup_in_click = True
                    break
                px = float(current_bg["x"]) + cx * cur_w
                py = float(current_bg["y"]) + cy * cur_h
                # 归一化坐标必须落在图片内部，留 2px 边界避免点到外层遮罩。
                if not _point_in_rect(px, py, current_bg):
                    self.logger.warning("[求解器] 点击坐标越界: (%.1f,%.1f) rect=%s", px, py, current_bg)
                    dup_in_click = True
                    break
                # 与已点过的最小距离（debug 用）
                min_dist = min(
                    (((px - ox) ** 2 + (py - oy) ** 2) ** 0.5 for ox, oy in clicked_pts),
                    default=None,
                )
                # 去重校验：与已点过的点距离 < 18px（近乎完全重合）才判重复；
                # geetest 相邻图标间距通常 > 30px，18px 阈值只拦真正的同点连击。
                for ox, oy in clicked_pts:
                    if (px - ox) ** 2 + (py - oy) ** 2 < 18 * 18:
                        self.logger.warning(
                            "[求解器] 第%d点 (%.0f,%.0f) 与已点 (%.0f,%.0f) 几乎重合，刷新换题",
                            ci + 1, px, py, ox, oy)
                        dup_in_click = True
                        break
                if dup_in_click:
                    break
                self.logger.info(
                    "[求解器] 第%d/%d点 归一化(%.3f,%.3f)→页面(%.0f,%.0f) 与已点最近%.0fpx",
                    ci + 1, len(points), cx, cy, px, py, min_dist or 999)
                # 调试：点击前截图（仅第1次尝试），供肉眼核对点击位置是否落在图标上
                if attempt == 0 and ci == 0 and self._debug_mode:
                    self._shot(page, f"before_click_p{ci}")
                # Camoufox humanize=True 时 page.mouse.click 自带人类化移动；只做
                # ±1px 微扰，避免小图标边缘误点，也避免过长的随机轨迹。
                try:
                    before_state = page.evaluate(self._CLICK_STATE_JS) or {}
                except Exception:
                    before_state = {}
                t_move0 = time.monotonic()
                try:
                    page.mouse.click(px + random.uniform(-1, 1), py + random.uniform(-1, 1))
                except Exception as exc:
                    self.logger.warning("[求解器] 点击失败(%s)，用原坐标重试", exc)
                    try:
                        page.mouse.click(px, py)
                    except Exception:
                        pass
                time.sleep(min(0.25, max(0.0, solve_deadline - time.monotonic())))
                try:
                    after_state = page.evaluate(self._CLICK_STATE_JS) or {}
                except Exception:
                    after_state = {}
                state_observable = bool(
                    before_state.get("observed") or after_state.get("observed")
                )
                if (state_observable
                        and after_state.get("count", 0) <= before_state.get("count", 0)):
                    self.logger.warning("[求解器] 第%d点未观察到选中状态，原坐标重试", ci + 1)
                    try:
                        page.mouse.click(px, py)
                    except Exception as exc:
                        self.logger.warning("[求解器] 第%d点重试失败: %s", ci + 1, exc)
                self.logger.debug("[求解器] 第%d点点击耗时 %.1fs",
                                  ci + 1, time.monotonic() - t_move0)
                clicked_pts.append((px, py))
                time.sleep(min(
                    random.uniform(0.5, 1.0),
                    max(0.0, solve_deadline - time.monotonic()),
                ))
            if dup_in_click:
                if self._debug_mode:
                    self._shot(page, "click_dup", question_dir=question_dir)
                if time.monotonic() >= solve_deadline:
                    raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
                self._refresh_captcha(page)
                continue
            if self._debug_mode:
                self._annotated_click_shot(page, question_dir, clicked_pts)
            self.logger.info("[求解器] %d 个点点击完成（总耗时 %.1fs），等 geetest 自动校验",
                             len(clicked_pts), time.monotonic() - t_click0)
            # geetest4 图标点选：点完所有图标后通常自动校验提交，无单独"确定"按钮；
            # 仍尝试找确定按钮点击（兼容部分形态），找不到不报错，直接等 /captcha 响应。
            remaining = solve_deadline - time.monotonic()
            if remaining <= 0:
                raise SendCodeError(f"解题超时（上限 {self.solve_timeout:.0f}s）")
            time.sleep(min(random.uniform(0.4, 0.8), remaining))
            # 首次确认后给 4s 响应；仍无响应时只允许再点一次同一实例的确认按钮。
            wait_deadline = min(solve_deadline, time.monotonic() + 12.0)
            confirm_rect, confirm_clicks = self._submit_and_wait(
                page, current_bg, wait_deadline
            )

            self._update_decision(question_dir, {
                "current_rect": current_bg,
                "click_points": [[round(x, 2), round(y, 2)] for x, y in clicked_pts],
                "confirm_button_rect": confirm_rect,
                "confirm_clicks": confirm_clicks,
                "captcha_response_code": self._captcha_result.get("code"),
                "click_state_after": after_state,
            })
            attempt += 1
            if not (self._captcha_result.get("ok") or self._captcha_result.get("err")):
                failure_type = "confirm_not_submitted" if confirm_rect else "click_not_effective"
                self._update_decision(question_dir, {
                    "status": "failed", "failure_type": failure_type,
                })
                self.logger.warning(
                    "[求解器] 点击后无 /captcha 响应（%s），重发验证码换新题",
                    failure_type,
                )
                refresh_before_clicks = True
            elif self._captcha_result.get("ok"):
                self._update_decision(question_dir, {
                    "status": "passed", "failure_type": None,
                    "solve_elapsed_seconds": round(time.monotonic() - solve_started_at, 3),
                })
            if attempt >= max_attempts and not self._captcha_result.get("ok"):
                raise SendCodeError(f"图标点选尝试 {max_attempts} 次仍未通过")

        if not self._captcha_result.get("ok"):
            raise SendCodeError(f"等待发送验证码超时（{self.timeout:.0f}s）")
        self.logger.info(
            "[监控] /captcha 校验通过，发码完成（页面跳转由后续注册步骤处理）")

    def _reset_captcha_result(self) -> bool:
        """清空上一题的 /captcha 结果；已通过则拒绝清空并返回 False。

        /captcha 的 2000 可能迟到（慢于 12s 的判错窗口）。此时验证码其实
        已经发出、邮件已在路上，但若把 ok 清掉，解题循环会继续换题重发，
        直到 solve_timeout 判失败——表现为「邮箱收到了码，流程却报解题超时」。
        因此 ok 一旦置位就必须粘住。
        """
        if self._captcha_result.get("ok"):
            self.logger.info("[求解器] /captcha 已通过（响应迟到），停止换题")
            return False
        self._captcha_result = {}
        return True

    def _resend_code(self, page) -> None:
        """重新点击发送验证码按钮；按钮因 60s 倒计时禁用时改用刷新换题兜底。"""
        if not self._reset_captcha_result():
            return
        self._no_widget_seconds = 0.0
        self._login_result = {}
        try:
            btn = page.locator(f"button:has-text({_SEND_BUTTON_TEXT!r})").first
            if btn.is_visible():
                btn.click(timeout=5_000)
                self.logger.info("[求解器] 已重新点击发送验证码")
                return
        except Exception as exc:
            self.logger.warning("[求解器] 重发点击失败(%s)，改用刷新换题", exc)
        self._refresh_captcha(page)

    def _refresh_captcha(self, page) -> None:
        """点刷新验证换一题（shadow DOM 坐标点击）。"""
        if not self._reset_captcha_result():
            return
        try:
            pos = page.evaluate(r"""(() => {
              const walk = (root) => {
                for (const el of root.querySelectorAll('*')) {
                  const c = el.className + '';
                  if (c.includes('geetest_refresh') && !c.includes('tips')) return el;
                  if (el.shadowRoot) { const r = walk(el.shadowRoot); if (r) return r; }
                }
              };
              const btn = walk(document);
              if (!btn) return null;
              const r = btn.getBoundingClientRect();
              return {x: r.x + r.width/2, y: r.y + r.height/2};
            })()""")
            if isinstance(pos, dict):
                page.mouse.click(pos["x"], pos["y"])
                self.logger.info("[求解器] 已点刷新换一题")
        except Exception as exc:
            self.logger.warning("[求解器] 点刷新失败: %s", exc)
        time.sleep(2.5)


    def _debug_dir(self) -> str:
        """返回当前 task 的独立调试目录。"""
        d = self.debug_root
        os.makedirs(d, exist_ok=True)
        return d

    def _shot(self, page, name: str, *, question_dir: str | None = None) -> str:
        """整页截图到 logs/debug，返回文件路径。"""
        try:
            directory = question_dir or self._debug_dir()
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(
                directory,
                f"{datetime.now().strftime('%H%M%S_%f')}_{name}.png",
            )
            page.screenshot(path=path, full_page=True)
            self.logger.info("[监控] 截图: %s", path)
            return path
        except Exception as exc:
            self.logger.warning("[监控] 截图失败: %s", exc)
            return ""

    def _annotated_click_shot(
        self, page, question_dir: str, points: list[tuple[float, float]]
    ) -> str:
        """保存当前视口并标出实际点击点，便于区分识别与坐标错误。"""
        raw_path = os.path.join(question_dir, "click_points_raw.png")
        out_path = os.path.join(question_dir, "click_points.png")
        try:
            page.screenshot(path=raw_path, full_page=False)
            import cv2

            image = cv2.imread(raw_path)
            if image is None:
                return raw_path
            for index, (x, y) in enumerate(points, start=1):
                center = (int(round(x)), int(round(y)))
                cv2.circle(image, center, 11, (0, 0, 255), 2)
                cv2.putText(image, str(index), (center[0] + 13, center[1] - 8),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 255), 2)
            cv2.imwrite(out_path, image)
            try:
                os.remove(raw_path)
            except OSError:
                pass
            return out_path
        except Exception as exc:
            self.logger.warning("[监控] 点击标注图保存失败: %s", exc)
            return ""

    def _widget_shot(self, page, question_dir: str, bg: dict) -> str:
        """保存当前可见 GeeTest 背景区域；失败时退回整页截图。"""
        path = os.path.join(question_dir, "widget.png")
        try:
            clip = {
                "x": max(0.0, float(bg["x"])),
                "y": max(0.0, float(bg["y"])),
                "width": float(bg["w"]),
                "height": float(bg["h"]),
            }
            if clip["width"] < 50 or clip["height"] < 50:
                raise ValueError("widget rect 无效")
            page.screenshot(path=path, clip=clip)
            return path
        except Exception:
            return self._shot(page, "widget", question_dir=question_dir)

    @staticmethod
    def _update_decision(question_dir: str, update: dict) -> None:
        """原子更新不含凭据的题目复盘 JSON。"""
        if not question_dir:
            return
        directory = Path(question_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "decision.json"
        data = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
        except (OSError, ValueError):
            data = {}
        data.update(update)
        tmp = directory / "decision.json.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _page_summary(self, page) -> str:
        """当前页面关键状态摘要（弹窗/iframe/图片）。"""
        try:
            return str(page.evaluate(
                r"""(() => {
                  const q = (s) => document.querySelectorAll(s).length;
                  const geetestEls = q('[class*=geetest], [id*=geetest]');
                  const iframes = [...document.querySelectorAll('iframe')]
                    .map(f => f.src.slice(0, 80));
                  const imgs = [...document.querySelectorAll(
                      '[class*=geetest] img, [class*=geetest] canvas')].length;
                  const tip = (document.querySelector(
                      '[class*=geetest] [class*=tip], .geetest_tip, '
                      + '.geetest_title_tip') || {}).textContent || '';
                  return JSON.stringify({geetest: geetestEls,
                      iframes: iframes.slice(0, 3), captchaImgs: imgs,
                      tip: tip.trim().slice(0, 60)});
                })()"""
            ) or "")
        except Exception as exc:
            return f"<eval失败: {exc}>"

    def monitor_page_until_redirect(self, page, target_domain: str, timeout: float = 60.0) -> bool:
        """监控页面直到重定向到目标域名。"""
        self.logger.info(f"[监控] 开始监控页面重定向到 {target_domain}，超时 {timeout}s")
        deadline = time.monotonic() + timeout
        last_url = page.url
        redirected = False

        # 当前页面已在目标域名（如 goto 已跟随跳转完成）→ 直接返回成功
        if target_domain in last_url:
            self.logger.info(f"[监控] 当前页面已在 {target_domain}: {last_url}")
            return True

        while time.monotonic() < deadline:
            current_url = page.url
            if current_url != last_url:
                self.logger.info(f"[监控] URL 变化: {last_url} -> {current_url}")
                last_url = current_url

                if target_domain in current_url:
                    self.logger.info(f"[监控] 检测到重定向到 {target_domain}!")
                    redirected = True
                    break

            # 截图监控
            if self._debug_mode:
                self._shot(page, "monitoring")

            time.sleep(2.0)

        if not redirected:
            self.logger.warning(f"[监控] 超时未检测到重定向到 {target_domain}")
        return redirected

    def _monitor(self, page, max_seconds: float = 0.0) -> None:
        """轮询页面状态并打日志；发现点选弹窗时截图。"""
        deadline = time.monotonic() + (max_seconds if max_seconds > 0 else self.timeout)
        shot_count = 0
        last_summary = ""
        n = 0
        while time.monotonic() < deadline:
            n += 1
            summary = self._page_summary(page)
            if summary != last_summary:
                self.logger.info("[监控 #%d] 页面状态: %s", n, summary[:400])
                last_summary = summary
            # 出现 geetest 元素且带图片/画布 → 弹窗已渲染，截图留档
            try:
                import json as _json

                data = _json.loads(summary) if summary.startswith("{") else {}
            except Exception:
                data = {}
            if data.get("captchaImgs") and shot_count < 5:
                shot_count += 1
                self._shot(page, f"captcha_{shot_count}")
            try:
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)


    def _fill_and_send(self, page, email: str) -> bool:
        """自动填邮箱并点发送按钮；元素找不到返回 False 转人工。"""
        # 等页面稳定（gt4.js 加载完成），再填表点击
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except Exception:
            pass
        time.sleep(2.0)
        self.logger.info("[求解器] 页面加载稳定，开始填写")

        try:
            email_input = page.locator(_EMAIL_SELECTOR).first
            email_input.wait_for(state="visible", timeout=15_000)
        except Exception:
            self.logger.warning("未找到邮箱输入框，转人工操作")
            return False
        # 填入并校验（最多重试3次）
        human = HumanInput(PlaywrightBackend(page), logger=self.logger)
        filled_ok = False
        value = ""  # 预初始化，避免赋值前抛异常时 except 引用 value → UnboundLocalError
        for attempt in range(3):
            try:
                human.type_text(email_input, email)
                value = (email_input.input_value() or "").strip()
                if value == email:
                    filled_ok = True
                    self.logger.info("[填写校验] 邮箱已正确填入: %s", value)
                    break
                email_input.fill("")
            except Exception as exc:
                self.logger.warning(
                    "[填写校验] 第%d次填入失败(%s): value=%r，重试", attempt + 1, exc, value
                )
        if not filled_ok:
            self.logger.error("[填写校验] 邮箱多次填写失败，转人工操作")
            return False
        try:
            # 点击 button 而非文字 <span>（get_by_text 定位到 span 点击不触发按钮 action，
            # 实测卡 30s + 弹窗 no box；用 button:has-text 精确点按钮本原）。
            # 再进一步：Playwright click 一旦卡 5s（如遮挡/htf com for a 夹层 cable trouble），
            # 改 JS dispatch click：直接调 element.click()，绕过 Playwright 的点击校验与
            # 抖动静默场景。
            btn = page.locator(f"button:has-text({_SEND_BUTTON_TEXT!r})").first
            btn.wait_for(state="visible", timeout=5_000)
            try:
                human.click(btn)
                self.logger.info("[发卡] 拟人化点击成功")
            except Exception as exc:
                self.logger.warning("[发卡] Playwright click 卡壳(%s)，改用 JS dispatch click", exc)
                page.evaluate(
                    f"() => {{ const b = document.querySelectorAll('button');"
                    f"for (const x of b) if (x.textContent.trim().includes('{_SEND_BUTTON_TEXT}')) {{ x.click(); break; }} }}"
                )
                self.logger.info("[发卡] JS dispatch click 已发出")
            self.logger.info("已填入邮箱并点击发送验证码，等待图标点选...")
            return True
        except Exception as exc:
            self.logger.warning("自动填写/点击失败(%s)，转人工操作", exc)
            return False


def _build_camoufox_proxy(proxy_str: str) -> dict:
    """把代理 URL 转换为 Playwright proxy dict。"""
    from urllib.parse import urlparse

    parsed = urlparse(proxy_str)
    server = f"{parsed.scheme}://{parsed.hostname}" if parsed.scheme and parsed.hostname else proxy_str
    if parsed.port:
        server = f"{server.rstrip('/')}:{parsed.port}"
    result: dict = {"server": server}
    if parsed.username:
        result["username"] = parsed.username
    if parsed.password:
        result["password"] = parsed.password
    return result


__all__ = ["BitdeerSignUpBrowser", "SendCodeError", "SIGN_UP_URL"]
