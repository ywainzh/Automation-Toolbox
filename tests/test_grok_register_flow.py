from __future__ import annotations

import unittest
from unittest import mock

from apps.grok.services import register_flow
from apps.grok.services.register_flow import FlowError, RegisteredAccount, RegisterFlow


class FakeBrowser:
    """记录调用顺序的假浏览器，覆盖 RegisterFlow 用到的全部接口。"""

    def __init__(self, *, fail_on: str = "", resend_available: bool = True):
        self.calls: list[str] = []
        self.fail_on = fail_on
        self.resend_available = resend_available
        self.entered = False
        self.exited = False
        self.profile_args: dict = {}

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False

    def _step(self, name: str):
        self.calls.append(name)
        if self.fail_on == name:
            raise RuntimeError(f"{name} boom")

    def open_signup_page(self):
        self._step("open")

    def fill_email_and_submit(self, email):
        self._step("email")

    def fill_code_and_submit(self, code):
        self.calls.append(f"code:{code}")

    def resend_code(self):
        self.calls.append("resend")
        return self.resend_available

    def fill_profile_and_submit(self, *, given_name, family_name, password):
        self._step("profile")
        self.profile_args = {
            "given_name": given_name,
            "family_name": family_name,
            "password": password,
        }

    def wait_for_sso_cookie(self, *, email, password):
        self._step("sso")
        return "jwt-token"


class FakeProvider:
    """按序返回验证码；元素为 TimeoutError 实例时抛出。

    :param clock: 传入时才模拟真实阻塞——超时后把时钟推进 ``elapse`` 秒
        （默认推进 ``timeout`` 秒）。
    """

    def __init__(self, *results, clock=None, elapse=None):
        self.results = list(results)
        self.timeouts: list[float] = []
        self.clock = clock
        self.elapse = elapse

    def wait_for_code(self, *, email, timeout):
        self.timeouts.append(timeout)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            if self.clock is not None:
                self.clock.now += timeout if self.elapse is None else self.elapse
            raise result
        return result


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def build_flow(browser, provider, **kwargs):
    kwargs.setdefault("code_timeout", 120.0)
    kwargs.setdefault("resend_after", 60.0)
    return RegisterFlow(browser=browser, code_provider=provider, **kwargs)


class RegisterFlowTests(unittest.TestCase):
    def test_happy_path_runs_all_steps_in_order(self):
        browser = FakeBrowser()
        flow = build_flow(browser, FakeProvider("XSB-802"))
        account = flow.run(email="a@b.com", password="Pw123456!")

        self.assertEqual(
            browser.calls, ["open", "email", "code:XSB-802", "profile", "sso"]
        )
        self.assertTrue(browser.entered and browser.exited)
        self.assertEqual(account.email, "a@b.com")
        self.assertEqual(account.sso, "jwt-token")
        self.assertEqual(account.password, "Pw123456!")
        self.assertTrue(account.given_name and account.family_name)

    def test_profile_receives_generated_name_and_password(self):
        browser = FakeBrowser()
        flow = build_flow(browser, FakeProvider("XSB-802"))
        account = flow.run(email="a@b.com", password="Pw123456!")

        self.assertEqual(browser.profile_args["password"], "Pw123456!")
        self.assertEqual(browser.profile_args["given_name"], account.given_name)
        self.assertEqual(browser.profile_args["family_name"], account.family_name)

    def test_on_registered_fires_after_code_submitted(self):
        browser = FakeBrowser()
        seen: list[tuple[str, str]] = []
        flow = build_flow(browser, FakeProvider("XSB-802"))
        flow.run(
            email="a@b.com",
            password="Pw1",
            on_registered=lambda *, email, password: seen.append((email, password)),
        )
        self.assertEqual(seen, [("a@b.com", "Pw1")])

    def test_on_registered_failure_does_not_abort_flow(self):
        browser = FakeBrowser()

        def boom(*, email, password):
            raise RuntimeError("callback down")

        flow = build_flow(browser, FakeProvider("XSB-802"))
        account = flow.run(email="a@b.com", password="Pw1", on_registered=boom)
        self.assertEqual(account.sso, "jwt-token")

    def test_resends_once_then_waits_remaining_budget(self):
        browser = FakeBrowser()
        clock = FakeClock()
        provider = FakeProvider(TimeoutError("no mail"), "QO7-TUD", clock=clock)
        flow = build_flow(browser, provider, code_timeout=120.0, resend_after=60.0)
        with mock.patch.object(register_flow.time, "monotonic", clock):
            flow.run(email="a@b.com", password="Pw1")

        self.assertIn("resend", browser.calls)
        self.assertEqual(browser.calls.index("resend"), browser.calls.index("email") + 1)
        # 首轮只等 resend_after，重发后接着等总预算里剩下的时间
        self.assertEqual(provider.timeouts, [60.0, 60.0])

    def test_resend_skipped_when_budget_already_spent(self):
        # 轮询溢出：首轮实际耗时超过总预算，此时不该再空等第二轮
        clock = FakeClock()
        provider = FakeProvider(TimeoutError("no mail"), clock=clock, elapse=70)
        flow = build_flow(FakeBrowser(), provider, code_timeout=60.0, resend_after=30.0)
        with mock.patch.object(register_flow.time, "monotonic", clock):
            with self.assertRaises(FlowError):
                flow.run(email="a@b.com", password="Pw1")
        self.assertEqual(provider.timeouts, [30.0])

    def test_no_resend_when_disabled(self):
        browser = FakeBrowser()
        provider = FakeProvider(TimeoutError("no mail"))
        flow = build_flow(browser, provider, resend_after=0)
        with self.assertRaises(FlowError):
            flow.run(email="a@b.com", password="Pw1")
        self.assertNotIn("resend", browser.calls)
        self.assertEqual(provider.timeouts, [120.0])

    def test_code_timeout_raises_flow_error(self):
        provider = FakeProvider(TimeoutError("x"), TimeoutError("y"))
        flow = build_flow(FakeBrowser(), provider)
        with self.assertRaises(FlowError) as ctx:
            flow.run(email="a@b.com", password="Pw1")
        self.assertIn("接码超时", str(ctx.exception))

    def test_browser_failure_is_wrapped_and_browser_closed(self):
        browser = FakeBrowser(fail_on="profile")
        flow = build_flow(browser, FakeProvider("XSB-802"))
        with self.assertRaises(FlowError) as ctx:
            flow.run(email="a@b.com", password="Pw1")
        self.assertIn("注册流程失败", str(ctx.exception))
        self.assertTrue(browser.exited)

    def test_rejects_non_positive_code_timeout(self):
        with self.assertRaises(ValueError):
            build_flow(FakeBrowser(), FakeProvider(), code_timeout=0)


class RegisteredAccountTests(unittest.TestCase):
    def test_to_line_matches_reference_format(self):
        account = RegisteredAccount(email="a@b.com", password="Pw1", sso="jwt")
        self.assertEqual(account.to_line(), "a@b.com----Pw1----jwt")

    def test_to_dict_includes_name_when_present(self):
        account = RegisteredAccount(
            email="a@b.com", password="Pw1", sso="jwt",
            given_name="Neo", family_name="Lin",
        )
        self.assertEqual(account.to_dict()["name"], "Neo Lin")

    def test_to_dict_omits_empty_name(self):
        account = RegisteredAccount(email="a@b.com", password="Pw1", sso="jwt")
        self.assertNotIn("name", account.to_dict())


if __name__ == "__main__":
    unittest.main()
