"""从旧 ProxyScrape / Bitdeer config.yaml 生成统一 nested config.yaml。

用法：
    python tools/migrate_config.py --proxy old_proxyscrape_config.yaml --bitdeer old_bitdeer_config.yaml --output config.yaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml

from tools.config_utils import deep_get, deep_merge, deep_set

COMMON_KEYS = [
    "impersonate",
    "timeout",
    "retries",
    "backoff",
    "proxy",
    "proxy_pool",
]

PROXY_APP_KEYS = [
    "base_url",
    "email",
    "password",
    "turnstile",
    "flow",
    "output",
]

BITDEER_APP_KEYS = [
    "password",
    "browser",
    "llm",
    "captcha",
    "output",
    "flow",
    "sub2api_account",
]


def _pick(a, b):
    return deep_merge(a or {}, b or {})


def _email_merge(proxy_cfg, bitdeer_cfg):
    proxy_email = deep_get(proxy_cfg, "email_verification", {}) or {}
    bit_email = deep_get(bitdeer_cfg, "email_verification", {}) or {}
    if proxy_email and bit_email:
        # Cloud Mail 合并时以非空 Bitdeer 字段优先，不需要覆盖 ProxyScrape 的通用轮询。
        merged = _pick(proxy_email, bit_email)
        cloud_proxy = deep_get(proxy_email, "cloud_mail", {}) or {}
        cloud_bit = deep_get(bit_email, "cloud_mail", {}) or {}
        merged["cloud_mail"] = _pick(cloud_proxy, cloud_bit)
    else:
        merged = proxy_email or bit_email or {}
    if merged.get("provider") is None and bit_email.get("provider"):
        merged["provider"] = bit_email["provider"]
    return merged


def migrate(proxy_cfg: dict | None = None, bitdeer_cfg: dict | None = None, *, prefer: str = "proxyscrape") -> dict:
    proxy_cfg = proxy_cfg or {}
    bitdeer_cfg = bitdeer_cfg or {}
    if prefer not in {"proxyscrape", "bitdeer"}:
        raise ValueError("prefer 必须是 proxyscrape 或 bitdeer")
    server = {"host": "127.0.0.1", "port": 8000, "python": ""}
    common = {}
    for key in COMMON_KEYS:
        first, second = (proxy_cfg, bitdeer_cfg) if prefer == "proxyscrape" else (bitdeer_cfg, proxy_cfg)
        val = deep_get(first, key, None)
        if val is None:
            val = deep_get(second, key, None)
        if val is not None:
            deep_set(common, key, val)

    proxy_pool = _pick(
        deep_get(proxy_cfg, "proxy_pool", {}) or {},
        deep_get(bitdeer_cfg, "proxy_pool", {}) or {},
    )
    common["proxy_pool"] = proxy_pool

    common["email_verification"] = _email_merge(proxy_cfg, bitdeer_cfg)

    sub = {}
    for cfg in (proxy_cfg, bitdeer_cfg):
        base_url = deep_get(cfg, "sub2api.base_url", "")
        if base_url and not sub.get("base_url"):
            sub = dict(deep_get(cfg, "sub2api", {}) or {})
    common["sub2api"] = sub or deep_get(proxy_cfg, "sub2api", {}) or deep_get(bitdeer_cfg, "sub2api", {}) or {}

    common["tasks"] = {"max_global_running": 1}

    apps = {
        "proxyscrape": {},
        "bitdeer": {},
    }
    for key in PROXY_APP_KEYS:
        val = deep_get(proxy_cfg, key, None)
        if val is not None:
            deep_set(apps["proxyscrape"], key, val)
    ps_email = deep_get(proxy_cfg, "email_verification", {}) or {}
    if ps_email.get("provider", "") not in ("", "mock") or any(
        ps_email.get(k) for k in ("manual_code", "code_file", "http", "microsoft")
    ):
        apps["proxyscrape"]["email_verification"] = {
            "provider": ps_email.get("provider", "mock"),
            "manual_code": ps_email.get("manual_code", ""),
            "code_file": ps_email.get("code_file", ""),
        }
    else:
        apps["proxyscrape"]["email_verification"] = {
            "provider": ps_email.get("provider", "mock"),
            "manual_code": ps_email.get("manual_code", ""),
            "code_file": ps_email.get("code_file", ""),
        }

    for key in BITDEER_APP_KEYS:
        val = deep_get(bitdeer_cfg, key, None)
        if val is not None:
            deep_set(apps["bitdeer"], key, val)
    bit_email = deep_get(bitdeer_cfg, "email_verification", {}) or {}
    apps["bitdeer"]["email_verification"] = {
        "provider": bit_email.get("provider", "mock"),
        "poll_interval": bit_email.get("poll_interval", 5),
        "timeout": bit_email.get("timeout", 30),
    }
    apps["bitdeer"]["defaults"] = {
        "count": 30,
        "concurrency": 3,
        "llm_concurrency": 2,
    }

    return {"server": server, "common": common, "apps": apps}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proxy", help="旧 ProxyScrape config.yaml")
    parser.add_argument("--bitdeer", help="旧 Bitdeer config.yaml")
    parser.add_argument("--output", default="config.unified.yaml")
    parser.add_argument("--prefer", choices=("proxyscrape", "bitdeer"), default="proxyscrape")
    args = parser.parse_args(argv)

    proxy_cfg = {}
    bitdeer_cfg = {}
    if args.proxy:
        with Path(args.proxy).open("r", encoding="utf-8") as f:
            proxy_cfg = yaml.safe_load(f) or {}
    if args.bitdeer:
        with Path(args.bitdeer).open("r", encoding="utf-8") as f:
            bitdeer_cfg = yaml.safe_load(f) or {}
    if not args.proxy and not args.bitdeer:
        parser.error("至少提供 --proxy 或 --bitdeer 之一")

    unified = migrate(proxy_cfg, bitdeer_cfg, prefer=args.prefer)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        yaml.safe_dump(unified, f, allow_unicode=True, sort_keys=False)
    print(out.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
