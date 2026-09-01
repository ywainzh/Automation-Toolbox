"""AnyunVPN 节点拉取入口。

用法::

    .\\venv\\Scripts\\python.exe run_anyun.py --count 3

流程：匿名注册一台虚拟 iOS 设备 → 拉节点列表 → 逐个换订阅链接 → 落盘。
``--count`` 是设备台数，每台设备拿到的链接凭据互不相同。

串行执行：同一出口 IP 上并发注册设备容易触发上游风控。
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime

import yaml

from apps.anyun.api.anyun import (
    BASE_URL,
    DEVICE_NAME,
    DEVICE_TYPE,
    OS_VERSION,
    USER_AGENT,
    AnyunClient,
)
from apps.anyun.services.harvest_flow import DeviceAccount, HarvestFlow
from shared.core.exit_check import log_exit
from shared.utils.logger import get_logger

logger = get_logger("anyun")


def _load_config(path: str) -> dict:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"配置文件不存在: {path}（可复制 config.example.yaml）")
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_get(cfg: dict, key: str, default=None):
    cur = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _build_client(cfg: dict, *, proxy: str, task_logger) -> AnyunClient:
    return AnyunClient(
        base_url=str(_deep_get(cfg, "api.base_url", BASE_URL)),
        device_name=str(_deep_get(cfg, "device.name", DEVICE_NAME)),
        os_version=str(_deep_get(cfg, "device.os_version", OS_VERSION)),
        device_type=str(_deep_get(cfg, "device.type", DEVICE_TYPE)),
        user_agent=str(_deep_get(cfg, "device.user_agent", USER_AGENT)),
        timeout=float(_deep_get(cfg, "timeout", 15)),
        retries=int(_deep_get(cfg, "retries", 3)),
        backoff=float(_deep_get(cfg, "backoff", 1.0)),
        proxy=proxy,
        logger=task_logger,
    )


def _save_account(account: DeviceAccount, output_dir: str) -> None:
    """产物落盘：完整记录进 devices.jsonl，纯链接进 nodes.txt 方便直接订阅。

    文件名刻意不叫 accounts.jsonl：bitdeer/grok 已经在同一个 output/<MMDD>/
    下写那个文件，而这里的记录是「设备 + 节点链接」，schema 完全不同，
    混进去会让读那个文件的人拿到两种结构。
    """
    os.makedirs(output_dir, exist_ok=True)
    out_dir = os.path.join(output_dir, datetime.now().strftime("%m%d"))
    os.makedirs(out_dir, exist_ok=True)
    line = json.dumps(account.to_dict(), ensure_ascii=False)
    with open(os.path.join(out_dir, "devices.jsonl"), "a", encoding="utf-8") as f:
        f.write(line + "\n")
    with open(os.path.join(out_dir, "nodes.txt"), "a", encoding="utf-8") as f:
        f.write("\n".join(account.links) + "\n")
    logger.info("结果已写入 %s", out_dir)


def _run_one_harvest(index: int, *, cfg: dict) -> bool:
    task_logger = get_logger(f"task_{index}")
    proxy = str(_deep_get(cfg, "proxy", "") or "").strip()
    client = None
    try:
        logger.info("---- 任务 %d ----", index)
        log_exit(task_logger, proxy)
        client = _build_client(cfg, proxy=proxy, task_logger=task_logger)
        account = HarvestFlow(client, logger=task_logger).run()
        _save_account(account, str(_deep_get(cfg, "output.dir", "output")))
        return True
    except Exception as exc:
        logger.error("任务 %d 拉取失败: %s", index, exc)
        return False
    finally:
        if client is not None:
            client.close()


def main(argv: list[str] | None = None, *, count: int = 1) -> int:
    parser = argparse.ArgumentParser(description="AnyunVPN 节点拉取")
    parser.add_argument("--count", type=int, default=count, help="注册设备台数")
    parser.add_argument("--config", type=str, default="config.yaml")
    args = parser.parse_args(argv)
    if args.count <= 0:
        parser.error("运行次数必须大于 0")

    cfg = _load_config(os.path.abspath(args.config))
    logger.info("计划注册 %d 台设备（串行）", args.count)
    results = [_run_one_harvest(index, cfg=cfg) for index in range(1, args.count + 1)]
    ok = sum(results)
    fail = len(results) - ok
    logger.info("==== 完成: 成功 %d, 失败 %d ====", ok, fail)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
