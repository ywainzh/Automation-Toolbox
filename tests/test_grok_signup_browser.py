"""GrokSignUpBrowser 的纯逻辑测试：不启动真实浏览器。

用假 page/context 替换 Playwright 对象，覆盖各步骤的状态机与重试判定。
元素定位走 ``evaluate_handle``，点击/输入由 :class:`FakeHuman` 顶掉——拟人化
输入本身在 ``test_human_input.py`` 单独覆盖，这里只关心状态机。
"""

from __future__ import annotations

import contextlib
import unittest
from unittest import mock

from apps.grok.providers import page_scripts as js
from apps.grok.providers.signup_browser import (
    EmailRejectedError,
    GrokSignUpBrowser,
    SignUpError,
    TurnstileTimeoutError,
    _camoufox_proxy,
)


@contextlib.contextmanager
def virtual_time():
    """让 ``time.sleep`` 推进虚拟时钟。

    被测代码的等待窗口按秒计（最长 8s×3），真实空转会让测试跑几十秒。
    """
    state = {"now": 1000.0}
    with mock.patch("time.monotonic", lambda: state["now"]), \
            mock.patch("time.sleep", lambda s: state.__setitem__("now", state["now"] + s)):
        yield state


class FakeElement:
    """ElementHandle 占位符。"""


ELEMENT = FakeElement()


def found(node=None, text="", state=""):
    """构造 ``FIND_*`` 脚本的返回值。"""
    return {"node": node, "text": text, "state": state}


class FakeProperty:
    def __init__(self, value):
        self.value = value

    def as_element(self):
        return self.value if isinstance(self.value, FakeElement) else None

    def json_value(self):
        return self.value


class FakeHandle:
    def __init__(self, data: dict):
        self.data = data
        self.disposed = False

    def get_property(self, name):
        return FakeProperty(self.data.get(name))

    def dispose(self):
        self.disposed = True


class FakeHuman:
    """记录拟人化动作的假 HumanInput。"""

    def __init__(self):
        self.typed: list[str] = []
        self.keys: list[str] = []
        self.clicks = 0
        self.points: list[tuple[float, float]] = []

    def type_text(self, target, text, *, verify=True):
        self.typed.append(text)

    def type_keys(self, text):
        self.keys.append(text)

    def click(self, target):
        self.clicks += 1

    def click_point(self, x, y):
        self.points.append((x, y))
        return True

    def pause(self, low=0.3, high=1.2):
        pass

    def reset_mouse(self, origin=None):
        pass


class FakePage:
    """按脚本常量返回预设结果；未登记的脚本返回 None / 空定位结果。"""

    def __init__(self, responses: dict, url: str = "https://accounts.x.ai/sign-up"):
        self.responses = responses
        self.url = url
        self.calls: list[str] = []
        self.goto_urls: list[str] = []
        self.frames: list = []
        self.handles: list[FakeHandle] = []

    def _resolve(self, script, arg):
        name = _script_name(script)
        self.calls.append(name)
        value = self.responses.get(name)
        if callable(value):
            return name, value(arg)
        if isinstance(value, list):
            return name, (value.pop(0) if value else None)
        return name, value

    def evaluate(self, script, arg=None):
        return self._resolve(script, arg)[1]

    def evaluate_handle(self, script, arg=None):
        name, value = self._resolve(script, arg)
        if value is None:
            value = found()
        if not isinstance(value, dict):
            raise AssertionError(f"{name} 必须返回 dict，收到 {value!r}")
        handle = FakeHandle(value)
        self.handles.append(handle)
        return handle

    def goto(self, url, **kwargs):
        self.goto_urls.append(url)
        self.url = url

    def on(self, *args):
        pass

    def query_selector(self, selector):
        return None


_SCRIPT_NAMES = {
    getattr(js, name): name
    for name in dir(js)
    if name.isupper() and isinstance(getattr(js, name), str)
}


def _script_name(script: str) -> str:
    return _SCRIPT_NAMES.get(script, "UNKNOWN")


def build_browser(page, *, cookies=None, **kwargs) -> GrokSignUpBrowser:
    browser = GrokSignUpBrowser(logger=mock.Mock(), **kwargs)
    browser._page = page
    browser._context = mock.Mock()
    browser._context.cookies.return_value = cookies or []
    browser._human_input = FakeHuman()
    return browser


class ConstructionTests(unittest.TestCase):
    def test_parses_window_size(self):
        browser = GrokSignUpBrowser(window_size="1600,1000", logger=mock.Mock())
        self.assertEqual((browser.window_width, browser.window_height), (1600, 1000))

    def test_rejects_non_positive_timeout(self):
        with self.assertRaises(ValueError):
            GrokSignUpBrowser(sso_timeout=0, logger=mock.Mock())

    def test_requires_started_page(self):
        with self.assertRaises(SignUpError):
            GrokSignUpBrowser(logger=mock.Mock()).open_signup_page()


class LocateTests(unittest.TestCase):
    def test_disposes_handle_after_reading(self):
        page = FakePage({"FIND_EMAIL_ENTRY": found(ELEMENT, "邮箱注册")})
        browser = build_browser(page)
        node, text, state = browser._locate(js.FIND_EMAIL_ENTRY)
        self.assertIs(node, ELEMENT)
        self.assertEqual((text, state), ("邮箱注册", ""))
        self.assertTrue(all(h.disposed for h in page.handles))

    def test_reports_error_state_when_script_throws(self):
        page = FakePage({})
        page.evaluate_handle = mock.Mock(side_effect=RuntimeError("页面已关闭"))
        node, _text, state = build_browser(page)._locate(js.FIND_EMAIL_ENTRY)
        self.assertIsNone(node)
        self.assertEqual(state, "error")


class OpenSignupPageTests(unittest.TestCase):
    def test_returns_when_email_form_already_present(self):
        page = FakePage({"SHELL_READY": True, "HAS_EMAIL_FORM": True})
        build_browser(page).open_signup_page()
        self.assertNotIn("FIND_EMAIL_ENTRY", page.calls)

    def test_clicks_email_entry_when_form_hidden(self):
        page = FakePage({
            "SHELL_READY": True,
            "HAS_EMAIL_FORM": [False, True, True],
            "FIND_EMAIL_ENTRY": found(ELEMENT, "Sign up with email"),
        })
        with virtual_time():
            browser = build_browser(page)
            browser.open_signup_page()
        self.assertIn("FIND_EMAIL_ENTRY", page.calls)
        self.assertEqual(browser._human_input.clicks, 1)

    def test_raises_when_form_never_appears(self):
        page = FakePage({
            "SHELL_READY": True, "HAS_EMAIL_FORM": False,
            "FIND_EMAIL_ENTRY": found(),
        })
        with virtual_time(), self.assertRaises(SignUpError):
            build_browser(page).open_signup_page()

    def test_raises_when_navigation_lands_off_domain(self):
        page = FakePage({}, url="https://example.com/blocked")
        page.goto = lambda url, **kw: None
        with self.assertRaises(SignUpError) as ctx:
            build_browser(page).open_signup_page()
        self.assertIn("打开注册页失败", str(ctx.exception))

    def test_dismisses_cookie_banner_when_present(self):
        page = FakePage({
            "SHELL_READY": True, "HAS_EMAIL_FORM": True,
            "FIND_COOKIE_DISMISS": found(ELEMENT, "OneTrust"),
        })
        with virtual_time():
            browser = build_browser(page)
            browser.open_signup_page()
        self.assertEqual(browser._human_input.clicks, 1)


class FillEmailTests(unittest.TestCase):
    def _responses(self, **overrides):
        base = {
            "FIND_EMAIL_INPUT": found(ELEMENT),
            "EMAIL_VALUE_OK": True,
            "FIND_EMAIL_SUBMIT": found(ELEMENT, "Sign up"),
            "EMAIL_PAGE_ADVANCED": True,
        }
        base.update(overrides)
        return base

    def test_submits_and_confirms_advance(self):
        page = FakePage(self._responses())
        with virtual_time():
            browser = build_browser(page)
            browser.fill_email_and_submit("a@b.com")
        self.assertIn("EMAIL_PAGE_ADVANCED", page.calls)
        self.assertEqual(browser._human_input.typed, ["a@b.com"])

    def test_raises_when_page_never_advances(self):
        page = FakePage(self._responses(EMAIL_PAGE_ADVANCED=False))
        browser = build_browser(page, step_timeout=5)
        with virtual_time(), self.assertRaises(EmailRejectedError):
            browser.fill_email_and_submit("a@b.com")

    def test_does_not_retype_while_value_survives(self):
        """拟人化输入很慢，值还在就只重试提交，不重新输入。"""
        page = FakePage(self._responses(EMAIL_PAGE_ADVANCED=False))
        browser = build_browser(page, step_timeout=15)
        with virtual_time(), self.assertRaises(EmailRejectedError):
            browser.fill_email_and_submit("a@b.com")
        self.assertEqual(browser._human_input.typed, ["a@b.com"])
        self.assertGreater(page.calls.count("FIND_EMAIL_SUBMIT"), 1)

    def test_retypes_after_page_resets_the_field(self):
        page = FakePage(self._responses(
            EMAIL_PAGE_ADVANCED=False, EMAIL_VALUE_OK=[True, False, True, False],
        ))
        browser = build_browser(page, step_timeout=15)
        with virtual_time(), self.assertRaises(EmailRejectedError):
            browser.fill_email_and_submit("a@b.com")
        self.assertGreater(len(browser._human_input.typed), 1)

    def test_clicks_entry_again_when_input_not_ready(self):
        page = FakePage({
            "FIND_EMAIL_INPUT": found(state="not-ready"),
            "FIND_EMAIL_ENTRY": found(),
        })
        browser = build_browser(page, step_timeout=5)
        with virtual_time(), self.assertRaises(EmailRejectedError):
            browser.fill_email_and_submit("a@b.com")
        self.assertIn("FIND_EMAIL_ENTRY", page.calls)

    def test_reloads_when_page_shell_stays_blank(self):
        page = FakePage({
            "FIND_EMAIL_INPUT": found(state="blank"),
            "FIND_EMAIL_ENTRY": found(),
            "SHELL_READY": False,
        })
        browser = build_browser(page, step_timeout=20)
        with virtual_time(), self.assertRaises(EmailRejectedError):
            browser.fill_email_and_submit("a@b.com")
        self.assertTrue(page.goto_urls)

    def test_falls_back_to_form_submit_without_button(self):
        page = FakePage(self._responses(
            FIND_EMAIL_SUBMIT=found(state="fallback"),
            SUBMIT_EMAIL_FALLBACK="form-submit",
        ))
        with virtual_time():
            browser = build_browser(page)
            browser.fill_email_and_submit("a@b.com")
        self.assertIn("SUBMIT_EMAIL_FALLBACK", page.calls)
        self.assertEqual(browser._human_input.clicks, 0)


class FillCodeTests(unittest.TestCase):
    def test_strips_hyphen_before_filling(self):
        page = FakePage({
            "FIND_CODE_INPUT": found(ELEMENT, state="aggregate"),
            "CODE_VALUE": "XSB802",
            "FIND_CODE_SUBMIT": found(ELEMENT, "Continue"),
        })
        with virtual_time():
            browser = build_browser(page)
            browser.fill_code_and_submit("XSB-802")
        self.assertEqual(browser._human_input.typed, ["XSB802"])

    def test_boxes_mode_types_into_focus_without_binding(self):
        """OTP 分格框敲完一格会自动跳格，不能按元素校验。"""
        page = FakePage({
            "FIND_CODE_INPUT": found(ELEMENT, state="boxes"),
            "CODE_VALUE": "ABC123",
            "FIND_CODE_SUBMIT": found(state="no-button"),
        })
        with virtual_time():
            browser = build_browser(page)
            browser.fill_code_and_submit("ABC123")
        self.assertEqual(browser._human_input.keys, ["ABC123"])
        self.assertEqual(browser._human_input.typed, [])

    def test_accepts_page_without_submit_button(self):
        page = FakePage({
            "FIND_CODE_INPUT": found(ELEMENT, state="aggregate"),
            "CODE_VALUE": "ABC123",
            "FIND_CODE_SUBMIT": found(state="no-button"),
        })
        with virtual_time():
            build_browser(page).fill_code_and_submit("ABC123")

    def test_passes_code_length_to_both_scripts(self):
        """定位和读值都要按验证码长度判分格框，少传参数会误判成聚合框。"""
        seen: dict[str, list] = {"find": [], "value": []}

        def record(key, result):
            def _inner(arg):
                seen[key].append(arg)
                return result
            return _inner

        page = FakePage({
            "FIND_CODE_INPUT": record("find", found(ELEMENT, state="boxes")),
            "CODE_VALUE": record("value", "ABC123"),
            "FIND_CODE_SUBMIT": found(state="no-button"),
        })
        with virtual_time():
            build_browser(page).fill_code_and_submit("ABC-123")
        self.assertEqual(seen["find"], [6])
        self.assertEqual(seen["value"], [6])

    def test_skips_code_step_when_page_jumped_to_profile(self):
        """xAI 有时提交邮箱后直接跳资料页，不该在这里空等到超时。"""
        page = FakePage({
            "FIND_CODE_INPUT": found(state="not-ready"),
            "HAS_PROFILE_FORM": True,
        })
        browser = build_browser(page, step_timeout=30)
        with virtual_time():
            browser.fill_code_and_submit("ABC123")
        self.assertEqual(browser._human_input.typed, [])
        self.assertEqual(browser._human_input.keys, [])

    def test_rejects_empty_code(self):
        with self.assertRaises(SignUpError):
            build_browser(FakePage({})).fill_code_and_submit("-")

    def test_raises_when_input_never_appears(self):
        page = FakePage({"FIND_CODE_INPUT": found(state="not-ready")})
        browser = build_browser(page, step_timeout=5)
        with virtual_time(), self.assertRaises(SignUpError):
            browser.fill_code_and_submit("ABC123")

    def test_retries_when_typed_value_mismatches(self):
        page = FakePage({
            "FIND_CODE_INPUT": found(ELEMENT, state="aggregate"),
            "CODE_VALUE": "ABC",
        })
        browser = build_browser(page, step_timeout=5)
        with virtual_time(), self.assertRaises(SignUpError) as ctx:
            browser.fill_code_and_submit("ABC123")
        self.assertIn("fill-failed", str(ctx.exception))


class FillProfileTests(unittest.TestCase):
    FIELDS = {"given": ELEMENT, "family": ELEMENT, "secret": ELEMENT, "state": ""}

    def test_fills_once_then_submits(self):
        page = FakePage({
            "FIND_PROFILE_FIELDS": self.FIELDS,
            "FIND_PROFILE_SUBMIT": found(ELEMENT, "完成注册"),
        })
        with virtual_time():
            browser = build_browser(page)
            browser.fill_profile_and_submit(
                given_name="Neo", family_name="Lin", password="Pw1"
            )
        self.assertEqual(page.calls.count("FIND_PROFILE_FIELDS"), 1)
        self.assertEqual(browser._human_input.typed, ["Neo", "Lin", "Pw1"])

    def test_waits_for_turnstile_then_submits(self):
        page = FakePage({
            "FIND_PROFILE_FIELDS": self.FIELDS,
            "FIND_PROFILE_SUBMIT": [
                found(state="wait-cloudflare:0"),
                found(state="wait-cloudflare:0"),
                found(ELEMENT, "完成注册"),
            ],
        })
        browser = build_browser(page, profile_timeout=5)
        with virtual_time(), mock.patch.object(browser, "_click_turnstile"):
            browser.fill_profile_and_submit(
                given_name="Neo", family_name="Lin", password="Pw1"
            )
        self.assertEqual(page.calls.count("FIND_PROFILE_FIELDS"), 1)

    def test_turnstile_stuck_raises_dedicated_error(self):
        page = FakePage({
            "FIND_PROFILE_FIELDS": self.FIELDS,
            "FIND_PROFILE_SUBMIT": found(state="wait-cloudflare:0"),
        })
        browser = build_browser(page, profile_timeout=40)
        with virtual_time(), mock.patch.object(browser, "_click_turnstile"), \
                self.assertRaises(TurnstileTimeoutError):
            browser.fill_profile_and_submit(
                given_name="Neo", family_name="Lin", password="Pw1"
            )

    def test_missing_form_reports_not_ready(self):
        page = FakePage({
            "FIND_PROFILE_FIELDS": {
                "given": None, "family": None, "secret": None, "state": "not-ready",
            },
        })
        browser = build_browser(page, profile_timeout=5)
        with virtual_time(), self.assertRaises(SignUpError) as ctx:
            browser.fill_profile_and_submit(
                given_name="Neo", family_name="Lin", password="Pw1"
            )
        self.assertIn("表单未就绪", str(ctx.exception))

    def test_partial_form_is_not_filled(self):
        """缺一个字段就不能填：资料页只有一次机会，填一半会废掉 Turnstile。"""
        page = FakePage({
            "FIND_PROFILE_FIELDS": {
                "given": ELEMENT, "family": ELEMENT, "secret": None, "state": "",
            },
        })
        browser = build_browser(page, profile_timeout=5)
        with virtual_time(), self.assertRaises(SignUpError):
            browser.fill_profile_and_submit(
                given_name="Neo", family_name="Lin", password="Pw1"
            )
        self.assertEqual(browser._human_input.typed, [])


class WaitForSsoTests(unittest.TestCase):
    def test_returns_sso_cookie(self):
        page = FakePage({})
        browser = build_browser(page, cookies=[{"name": "sso", "value": "jwt"}])
        self.assertEqual(
            browser.wait_for_sso_cookie(email="a@b.com", password="P"), "jwt"
        )

    def test_falls_back_to_sso_rw(self):
        page = FakePage({})
        browser = build_browser(page, cookies=[{"name": "sso-rw", "value": "rw"}])
        self.assertEqual(
            browser.wait_for_sso_cookie(email="a@b.com", password="P"), "rw"
        )

    def test_prefers_sso_over_sso_rw(self):
        page = FakePage({})
        browser = build_browser(page, cookies=[
            {"name": "sso-rw", "value": "rw"}, {"name": "sso", "value": "jwt"},
        ])
        self.assertEqual(
            browser.wait_for_sso_cookie(email="a@b.com", password="P"), "jwt"
        )

    def test_does_not_navigate_while_signing_in(self):
        page = FakePage({"SIGNING_IN": True})
        browser = build_browser(page, sso_timeout=20)
        with virtual_time(), self.assertRaises(SignUpError):
            browser.wait_for_sso_cookie(email="a@b.com", password="P")
        self.assertEqual(page.goto_urls, [])

    def test_signs_in_when_login_form_detected(self):
        page = FakePage({
            "SIGNING_IN": False,
            "IS_FINAL_SIGNUP_PAGE": False,
            "HAS_SIGNIN_FORM": True,
            "FIND_SIGNIN_FIELDS": {
                "email": ELEMENT, "secret": ELEMENT, "button": ELEMENT, "state": "",
            },
        })
        browser = build_browser(page, sso_timeout=20)
        with virtual_time(), self.assertRaises(SignUpError):
            browser.wait_for_sso_cookie(email="a@b.com", password="P")
        self.assertIn("FIND_SIGNIN_FIELDS", page.calls)
        self.assertLessEqual(page.calls.count("FIND_SIGNIN_FIELDS"), 2)
        self.assertEqual(browser._human_input.typed[:2], ["a@b.com", "P"])

    def test_signin_skips_email_when_already_filled(self):
        page = FakePage({
            "SIGNING_IN": False,
            "IS_FINAL_SIGNUP_PAGE": False,
            "HAS_SIGNIN_FORM": True,
            "FIND_SIGNIN_FIELDS": {
                "email": ELEMENT, "secret": ELEMENT, "button": ELEMENT,
                "state": "email-filled",
            },
        })
        browser = build_browser(page, sso_timeout=20)
        with virtual_time(), self.assertRaises(SignUpError):
            browser.wait_for_sso_cookie(email="a@b.com", password="P")
        self.assertNotIn("a@b.com", browser._human_input.typed)

    def test_timeout_message_lists_seen_cookies(self):
        page = FakePage({"SIGNING_IN": True})
        browser = build_browser(
            page, sso_timeout=20, cookies=[{"name": "anon", "value": "1"}]
        )
        with virtual_time(), self.assertRaises(SignUpError) as ctx:
            browser.wait_for_sso_cookie(email="a@b.com", password="P")
        self.assertIn("anon", str(ctx.exception))


class TurnstileRetryTests(unittest.TestCase):
    def test_first_click_waits_for_grace_period(self):
        should = GrokSignUpBrowser._should_click_turnstile
        self.assertFalse(should(waiting_since=100.0, last_click=0.0, now=101.0))
        self.assertTrue(should(waiting_since=100.0, last_click=0.0, now=104.0))

    def test_subsequent_clicks_respect_interval(self):
        should = GrokSignUpBrowser._should_click_turnstile
        self.assertFalse(should(waiting_since=100.0, last_click=110.0, now=115.0))
        self.assertTrue(should(waiting_since=100.0, last_click=110.0, now=119.0))

    def test_page_level_click_uses_human_trajectory(self):
        page = FakePage({})
        page.query_selector = lambda selector: mock.Mock(
            bounding_box=lambda: {"x": 10.0, "y": 20.0, "width": 300.0, "height": 65.0}
        )
        browser = build_browser(page)
        browser._click_turnstile()
        self.assertEqual(browser._human_input.points, [(34.0, 52.5)])


class CamoufoxProxyTests(unittest.TestCase):
    def test_plain_proxy(self):
        self.assertEqual(
            _camoufox_proxy("http://127.0.0.1:7897"),
            {"server": "http://127.0.0.1:7897"},
        )

    def test_proxy_with_credentials(self):
        result = _camoufox_proxy("http://user:pass@host:8080")
        self.assertEqual(result["server"], "http://host:8080")
        self.assertEqual(result["username"], "user")
        self.assertEqual(result["password"], "pass")


if __name__ == "__main__":
    unittest.main()
