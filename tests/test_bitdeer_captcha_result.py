"""迟到的 /captcha 2000 不得被换题逻辑清掉。

真实故障：/captcha 响应慢于 12s 判错窗口，验证码其实已经发出（邮箱能收到码），
但换题/重发把 ok 清空，解题循环继续跑到 solve_timeout，整轮注册被判失败。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from apps.bitdeer.providers.captcha.camoufox_sign_up import BitdeerSignUpBrowser


def _browser() -> BitdeerSignUpBrowser:
    obj = object.__new__(BitdeerSignUpBrowser)
    obj.logger = logging.getLogger("test")
    obj._captcha_result = {}
    obj._login_result = {}
    obj._no_widget_seconds = 0.0
    return obj


def test_reset_clears_when_not_passed():
    b = _browser()
    b._captcha_result = {"err": "code=2538", "code": 2538}
    assert b._reset_captcha_result() is True
    assert b._captcha_result == {}


def test_reset_refuses_to_discard_a_passed_captcha():
    b = _browser()
    b._captcha_result = {"ok": True, "code": 2000}
    assert b._reset_captcha_result() is False
    assert b._captcha_result["ok"] is True


def test_resend_code_is_a_noop_after_captcha_passed():
    b = _browser()
    b._captcha_result = {"ok": True, "code": 2000}
    b._login_result = {"kept": 1}
    clicked = []
    page = SimpleNamespace(locator=lambda *a, **k: clicked.append(a) or None)

    b._resend_code(page)

    assert b._captcha_result["ok"] is True
    assert clicked == [], "已通过还重发验证码，会作废已发出的码"
    assert b._login_result == {"kept": 1}


def test_refresh_captcha_is_a_noop_after_captcha_passed():
    b = _browser()
    b._captcha_result = {"ok": True, "code": 2000}
    evaluated = []
    page = SimpleNamespace(evaluate=lambda *a, **k: evaluated.append(a) or None)

    b._refresh_captcha(page)

    assert b._captcha_result["ok"] is True
    assert evaluated == [], "已通过还换题，会把成功状态丢掉"
