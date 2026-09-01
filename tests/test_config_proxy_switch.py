"""运行参数「走代理流量」开关的行为测试。"""
from __future__ import annotations

import os

import pytest

from tools.config_utils import _PROXY_ENV_VARS, apply_proxy_switch, flatten_app_config


def _cfg() -> dict:
    return {
        "common": {
            "proxy": "http://user:secret@1.2.3.4:2260",
            "proxy_pool": {"enabled": True, "file": "proxies.txt"},
        },
        "apps": {"bitdeer": {}, "proxyscrape": {}},
    }


@pytest.fixture
def proxy_env(monkeypatch):
    for name in _PROXY_ENV_VARS:
        monkeypatch.setenv(name, "http://127.0.0.1:7897")


def test_switch_on_keeps_configured_proxy(proxy_env):
    cfg = _cfg()
    apply_proxy_switch(cfg, "bitdeer", True)
    flat = flatten_app_config(cfg, "bitdeer")
    assert flat["proxy"] == "http://user:secret@1.2.3.4:2260"
    assert flat["proxy_pool"]["enabled"] is True
    assert os.environ.get("HTTPS_PROXY") == "http://127.0.0.1:7897"


def test_switch_off_clears_proxy_pool_and_env(proxy_env):
    cfg = _cfg()
    apply_proxy_switch(cfg, "bitdeer", False)
    flat = flatten_app_config(cfg, "bitdeer")
    assert flat["proxy"] == ""
    assert flat["proxy_pool"]["enabled"] is False
    assert flat["proxy_pool"]["file"], "只关开关，不该丢掉代理池文件配置"
    for name in _PROXY_ENV_VARS:
        assert name not in os.environ, f"{name} 未清除，仍会回退到系统代理"


def test_switch_off_does_not_touch_common_or_other_apps(proxy_env):
    cfg = _cfg()
    apply_proxy_switch(cfg, "proxyscrape", False)
    assert cfg["common"]["proxy"] == "http://user:secret@1.2.3.4:2260"
    assert flatten_app_config(cfg, "bitdeer")["proxy"] == (
        "http://user:secret@1.2.3.4:2260"
    )


def test_switch_off_makes_proxy_helpers_report_direct(proxy_env):
    from shared.core.proxy import proxy_server_url, resolve_proxies

    cfg = _cfg()
    apply_proxy_switch(cfg, "proxyscrape", False)
    proxy = flatten_app_config(cfg, "proxyscrape")["proxy"]
    assert proxy_server_url(proxy) == ""
    assert resolve_proxies(proxy) is None
