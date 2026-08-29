"""Grok 任务入口：从统一 nested config 展开后运行 app 内的 CLI 流程。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tools.config_utils import (
    DEFAULT_CONFIG_PATH,
    apply_proxy_switch,
    deep_set,
    load_yaml,
    write_flat_config,
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Grok 自动注册")
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="统一配置文件路径")
    p.add_argument("--count", type=int, default=None, help="连续注册数量")
    p.add_argument("--password", type=str, default="", help="指定密码")
    p.add_argument("--output-dir", help="本次运行的独立产物目录（默认使用配置值）")
    headless = p.add_mutually_exclusive_group()
    headless.add_argument("--headless", dest="headless", action="store_true",
                          help="本次运行使用无头模式")
    headless.add_argument("--no-headless", dest="headless", action="store_false",
                          help="本次运行显示浏览器窗口")
    p.set_defaults(headless=None)
    sub2api = p.add_mutually_exclusive_group()
    sub2api.add_argument("--import-sub2api", dest="import_sub2api", action="store_true",
                         help="本次运行成功后导入账号到 Sub2API")
    sub2api.add_argument("--no-import-sub2api", dest="import_sub2api", action="store_false",
                         help="本次运行不导入账号到 Sub2API")
    p.set_defaults(import_sub2api=None)
    proxy = p.add_mutually_exclusive_group()
    proxy.add_argument("--use-proxy", dest="use_proxy", action="store_true",
                       help="本次运行走配置好的代理")
    proxy.add_argument("--no-use-proxy", dest="use_proxy", action="store_false",
                       help="本次运行走本地直连（忽略配置与系统代理环境变量）")
    p.set_defaults(use_proxy=None)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cfg = load_yaml(args.config)
    if args.output_dir:
        deep_set(cfg, "apps.grok.output.dir", str(Path(args.output_dir).resolve()))
    if args.headless is not None:
        deep_set(cfg, "apps.grok.browser.headless", args.headless)
    if args.import_sub2api is not None:
        deep_set(cfg, "apps.grok.sub2api_account.enabled", args.import_sub2api)
    if args.use_proxy is not None:
        apply_proxy_switch(cfg, "grok", args.use_proxy)
    defaults = cfg.get("apps", {}).get("grok", {}).get("defaults", {}) or {}
    count = args.count if args.count is not None else int(defaults.get("count", 1))

    runtime_path = None
    if args.output_dir:
        runtime_path = ROOT / "data" / "runtime" / "jobs" / Path(args.output_dir).name / "grok.yaml"
    flat_path = write_flat_config(cfg, "grok", path=runtime_path)
    from apps.grok.main import main as run_legacy

    legacy_argv = ["--config", str(flat_path), "--count", str(count)]
    if args.password:
        legacy_argv += ["--password", args.password]
    return run_legacy(legacy_argv)


if __name__ == "__main__":
    raise SystemExit(main())
