"""统一 nested config 工具：读取、深合并、按任务展开为旧版扁平配置。

本文件不打印任何 secret 值。
"""
from __future__ import annotations

import copy
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "config.yaml"

_PATH_KEYS = {
    "proxy_pool.file",
    "email_verification.microsoft.pool_file",
    "email_verification.cloud_mail.pool_file",
    "output.dir",
}


def load_yaml(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"配置文件不存在: {p}（可复制 config.example.yaml）")
    with p.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"配置文件顶层必须是 mapping: {p}")
    return data


def deep_get(cfg: dict[str, Any], key: str, default: Any = None) -> Any:
    cur: Any = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def deep_set(cfg: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    cur = cfg
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并。override 中的 mapping 覆盖 base 中同名 mapping 的对应 key。"""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _absolute_project_path(value: Any) -> Any:
    """把可能相对项目根目录的路径转换为绝对路径。"""
    if not isinstance(value, str) or not value.strip():
        return value
    p = Path(os.path.expandvars(os.path.expanduser(value)))
    if not p.is_absolute():
        p = ROOT / p
    return str(p.resolve())


def _absolutize_paths(data: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(data)
    for key in _PATH_KEYS:
        parts = key.split(".")
        cur = out
        for part in parts[:-1]:
            if not isinstance(cur, dict):
                break
            cur = cur.get(part, {})
        if isinstance(cur, dict):
            raw = cur.get(parts[-1])
            if raw is not None:
                cur[parts[-1]] = _absolute_project_path(raw)
    return out


def _flatten_legacy_common(cfg: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(deep_get(cfg, "common", {}) or {})


def flatten_app_config(cfg: dict[str, Any], app_id: str) -> dict[str, Any]:
    """把 nested config 展开为指定任务的旧版扁平 config 结构。

    优先级：common 为底，apps.<app_id> 深合并覆盖。
    """
    common = _flatten_legacy_common(cfg)
    app_cfg = deep_get(cfg, f"apps.{app_id}", {}) or {}
    flat = deep_merge(common, app_cfg)
    flat = _absolutize_paths(flat)
    return flat


def write_flat_config(cfg: dict[str, Any], app_id: str, path: str | Path | None = None) -> Path:
    flat = flatten_app_config(cfg, app_id)
    if path is None:
        path = ROOT / "data" / "runtime" / f"{app_id}.yaml"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as f:
        yaml.safe_dump(flat, f, allow_unicode=True, sort_keys=False)
    return target


def is_nested_config(cfg: dict[str, Any]) -> bool:
    return isinstance(cfg.get("apps"), dict) and bool(cfg.get("apps"))


# 关代理时要摘掉的环境变量。前四个是 shared.core.proxy 的回退来源，
# ALL_PROXY 则是 libcurl（curl_cffi）自己会读的。
_PROXY_ENV_VARS = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
)


def apply_proxy_switch(cfg: dict[str, Any], app_id: str, use_proxy: bool) -> None:
    """应用运行参数里的「启用代理」开关（就地改 cfg）。

    关代理时不能只清配置：``shared.core.proxy`` 在代理为空时会回退读环境变量，
    而 ``run_<app>.py`` 是**进程内 import** 内层 main，没有子进程边界可隔离，
    只能在同进程里把这几个变量摘掉，否则「不勾选」仍会走本机系统代理。

    开代理时不做任何事——直接让设置页配好的 ``common.proxy`` 生效。
    """
    if use_proxy:
        return
    deep_set(cfg, f"apps.{app_id}.proxy", "")
    deep_set(cfg, f"apps.{app_id}.proxy_pool.enabled", False)
    for name in _PROXY_ENV_VARS:
        os.environ.pop(name, None)
