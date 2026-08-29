"""出口 IP 探测与归属查询。

三个应用共用：注册前把「实际走出去的公网 IP + 地区/ISP」打印到日志，
否则配了代理只能看到本地桥地址，出问题时分不清是代理没生效还是站点拒绝。

黑名单来自实测：CF 对这些 ISP 风控极严，命中直接换代理比重试划算。
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.request

# 出口 IP 黑名单（drission 与 camoufox 两个引擎共用）
BLOCKED_ASN_NUMS = {5650, 7922}          # Frontier / Comcast
BLOCKED_ISP_SUBSTR = (
    "comcast cable",
    "comcast ip services",
    "frontier communications",
)

_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_IP_SOURCES = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://icanhazip.com",
)


def resolve_exit_ip(proxy_url: str, timeout: float = 8.0) -> str:
    """经代理多源探测出口公网 IP（供 geoip 使用）；失败返回空串。"""
    proxy_str = (proxy_url or "").strip()
    handler = (
        urllib.request.ProxyHandler({"http": proxy_str, "https": proxy_str})
        if proxy_str
        else urllib.request.ProxyHandler({})
    )
    opener = urllib.request.build_opener(handler)
    deadline = time.monotonic() + max(2.0, min(timeout, 20.0))
    for url in _IP_SOURCES:
        try:
            raw = opener.open(url, timeout=6).read().decode("utf-8", "replace")
            ip = raw.strip()
            if _IPV4.fullmatch(ip):
                return ip
        except Exception:
            if time.monotonic() > deadline:
                break
    return ""


def lookup_exit_meta(ip: str) -> dict:
    """查出口 IP 归属（ASN/ISP/城市/时区），强制直连；失败返回空 dict。"""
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
            "country": data.get("country") or "",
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
    if asn in BLOCKED_ASN_NUMS:
        return True, f"命中黑名单 ASN{asn}: {blob}"
    for key in BLOCKED_ISP_SUBSTR:
        if key in blob:
            return True, f"命中黑名单 ISP '{key}': {blob}"
    return False, f"出口信誉检查通过: {blob or ip}"


def format_exit(ip: str, meta: dict | None = None) -> str:
    """拼成 ``1.2.3.4（tokyo, japan, some isp）``，缺字段自动省略。"""
    if not ip:
        return "未知（探测失败）"
    info = meta if meta is not None else lookup_exit_meta(ip)
    parts = [
        str(info.get(key) or "").strip()
        for key in ("city", "country", "isp")
    ]
    detail = ", ".join(p for p in parts if p)
    return f"{ip}（{detail}）" if detail else ip


def log_exit(logger: logging.Logger, proxy_url: str, *, timeout: float = 8.0) -> str:
    """探测并打印当前出口，返回出口 IP（失败返回空串）。

    proxy_url 可能带账号密码，绝不打印；只输出探测到的出口 IP 与归属。
    """
    ip = resolve_exit_ip(proxy_url, timeout=timeout)
    if not ip:
        logger.warning(
            "出口 IP 探测失败%s，无法确认代理是否生效",
            "（已配置代理）" if (proxy_url or "").strip() else "（直连）",
        )
        return ""
    label = "代理已启用" if (proxy_url or "").strip() else "直连"
    logger.info("%s: 出口 %s", label, format_exit(ip))
    return ip
