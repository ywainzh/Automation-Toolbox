"""ProxyScrape 任务入口：从统一 nested config 展开后运行旧版 CLI 流程。"""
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
    p = argparse.ArgumentParser(description="ProxyScrape 自动注册")
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="统一配置文件路径")
    p.add_argument("--password", help="注册密码")
    p.add_argument("--count", type=int, default=1, help="注册次数")
    p.add_argument("--turnstile-token", help="手动传入 Turnstile token")
    p.add_argument("--proxy-file", help="代理文件路径（覆盖 config）")
    p.add_argument("--output-dir", help="本次运行的独立产物目录（默认使用配置值）")
    sub2api = p.add_mutually_exclusive_group()
    sub2api.add_argument("--save-sub2api", dest="save_sub2api", action="store_true",
                         help="本次运行成功后保存节点到 Sub2API")
    sub2api.add_argument("--no-save-sub2api", dest="save_sub2api", action="store_false",
                         help="本次运行不保存节点到 Sub2API")
    p.set_defaults(save_sub2api=None)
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
        deep_set(cfg, "apps.proxyscrape.output.dir", str(Path(args.output_dir).resolve()))
    if args.save_sub2api is not None:
        deep_set(cfg, "common.sub2api.enabled", args.save_sub2api)
    if args.use_proxy is not None:
        apply_proxy_switch(cfg, "proxyscrape", args.use_proxy)
    runtime_path = None
    if args.output_dir:
        runtime_path = ROOT / "data" / "runtime" / "jobs" / Path(args.output_dir).name / "proxyscrape.yaml"
    flat_path = write_flat_config(cfg, "proxyscrape", path=runtime_path)
    from apps.proxyscrape.main import main as run_legacy

    legacy_argv = ["--config", str(flat_path)]
    if args.password:
        legacy_argv += ["--password", args.password]
    if args.turnstile_token:
        legacy_argv += ["--turnstile-token", args.turnstile_token]
    if args.proxy_file:
        legacy_argv += ["--proxy-file", args.proxy_file]
    return run_legacy(legacy_argv, count=args.count)


if __name__ == "__main__":
    raise SystemExit(main())
