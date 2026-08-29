"""Bitdeer 任务入口：从统一 nested config 展开后运行旧版 CLI 流程。"""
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
    p = argparse.ArgumentParser(description="Bitdeer 自动注册")
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="统一配置文件路径")
    p.add_argument("--count", type=int, default=None, help="连续注册数量")
    p.add_argument("--concurrency", type=int, default=None, help="同时运行的注册任务数")
    p.add_argument("--llm-concurrency", type=int, default=None, help="最大 LLM 调用数")
    p.add_argument("--allow-shared-egress", action="store_true", help="允许多个任务共享出口")
    p.add_argument("--password", type=str, default="", help="指定密码")
    p.add_argument("--output-dir", help="本次运行的独立产物目录（默认使用配置值）")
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
        deep_set(cfg, "apps.bitdeer.output.dir", str(Path(args.output_dir).resolve()))
    if args.import_sub2api is not None:
        deep_set(cfg, "apps.bitdeer.sub2api_account.enabled", args.import_sub2api)
    if args.use_proxy is not None:
        apply_proxy_switch(cfg, "bitdeer", args.use_proxy)
    defaults = cfg.get("apps", {}).get("bitdeer", {}).get("defaults", {}) or {}
    count = args.count if args.count is not None else int(defaults.get("count", 1))
    concurrency = args.concurrency if args.concurrency is not None else int(defaults.get("concurrency", 3))
    llm_concurrency = args.llm_concurrency if args.llm_concurrency is not None else int(defaults.get("llm_concurrency", 2))

    runtime_path = None
    if args.output_dir:
        runtime_path = ROOT / "data" / "runtime" / "jobs" / Path(args.output_dir).name / "bitdeer.yaml"
    flat_path = write_flat_config(cfg, "bitdeer", path=runtime_path)
    from apps.bitdeer.main import main as run_legacy

    legacy_argv = ["--config", str(flat_path), "--count", str(count), "--concurrency", str(concurrency),
                   "--llm-concurrency", str(llm_concurrency)]
    if args.allow_shared_egress:
        legacy_argv.append("--allow-shared-egress")
    if args.password:
        legacy_argv += ["--password", args.password]
    return run_legacy(legacy_argv)


if __name__ == "__main__":
    raise SystemExit(main())
