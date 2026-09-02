"""粘性会话代理占位符的替换行为。"""
from __future__ import annotations

from shared.core.proxy import (
    proxy_has_session_slot,
    render_proxy_session,
    resolve_proxies,
)

GATEWAY = "http://Default.{session}:pw@gw.test:2260"


def test_detects_placeholder():
    assert proxy_has_session_slot(GATEWAY) is True
    assert proxy_has_session_slot("http://Default.me:pw@gw.test:2260") is False
    assert proxy_has_session_slot("") is False


def test_renders_distinct_usernames_per_session():
    first = render_proxy_session(GATEWAY, "t1_a1b2c3")
    second = render_proxy_session(GATEWAY, "t2_d4e5f6")
    assert first == "http://Default.t1_a1b2c3:pw@gw.test:2260"
    assert first != second


def test_strips_characters_that_would_break_the_url():
    rendered = render_proxy_session(GATEWAY, "t1:evil@host")
    assert rendered == "http://Default.t1evilhost:pw@gw.test:2260"


def test_empty_session_falls_back_instead_of_leaving_placeholder():
    rendered = render_proxy_session(GATEWAY, "")
    assert "{session}" not in rendered
    assert rendered == "http://Default.default:pw@gw.test:2260"


def test_passthrough_when_no_placeholder():
    plain = "http://Default.me:pw@gw.test:2260"
    assert render_proxy_session(plain, "t1") == plain


def test_rendered_url_is_usable_as_proxies_dict():
    rendered = render_proxy_session(GATEWAY, "t1")
    proxies = resolve_proxies(rendered)
    assert proxies == {"http": rendered, "https": rendered}
