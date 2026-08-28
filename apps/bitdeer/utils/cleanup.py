"""日志/缓存清理：删除超过指定时长的调试截图与空目录。

- 调试截图位于 ``logs/debug/``（与账号结果 ``output/`` 分离）；
- 账号结果（``output/MMDD/``）永不清理。
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone


def cleanup_old_files(
    dir_path: str,
    *,
    max_age: timedelta = timedelta(days=1),
    patterns: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".json"),
    logger: logging.Logger | None = None,
) -> int:
    """删除 dir_path 下修改时间早于 now-max_age 且后缀在 patterns 内的文件。

    返回删除的文件数。目录不存在时返回 0。
    """
    log = logger or logging.getLogger(__name__)
    if not os.path.isdir(dir_path):
        return 0
    cutoff_ts = time.time() - max_age.total_seconds()
    removed = 0
    try:
        entries = os.listdir(dir_path)
    except OSError as exc:
        log.warning("[清理] 无法列出 %s: %s", dir_path, exc)
        return 0
    for name in entries:
        full = os.path.join(dir_path, name)
        if not os.path.isfile(full):
            continue
        if not name.lower().endswith(patterns):
            continue
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            continue
        if mtime < cutoff_ts:
            try:
                os.remove(full)
                removed += 1
            except OSError as exc:
                log.warning("[清理] 删除 %s 失败: %s", full, exc)
    if removed:
        log.info("[清理] 从 %s 删除 %d 个超过 %s 的缓存文件",
                 dir_path, removed, max_age)
    return removed


def cleanup_empty_dirs(
    root: str, *, logger: logging.Logger | None = None
) -> int:
    """删除 root 下空的子目录（自底向上），保留 root 本身。返回删除数。"""
    log = logger or logging.getLogger(__name__)
    if not os.path.isdir(root):
        return 0
    removed = 0
    for base, dirs, _files in os.walk(root, topdown=False):
        if base == root:
            continue
        if not dirs and not os.listdir(base):
            try:
                os.rmdir(base)
                removed += 1
            except OSError:
                pass
    if removed:
        log.info("[清理] 删除 %d 个空子目录（根 %s）", removed, root)
    return removed


def run_daily_cleanup(
    *, base_dir: str = "", logger: logging.Logger | None = None
) -> dict:
    """项目级清理入口：清理 logs/debug 下超过 1 天的截图缓存 + 空目录。

    base_dir 为项目根目录；默认相对当前工作目录。
    """
    log = logger or logging.getLogger(__name__)
    root = os.path.abspath(base_dir) if base_dir else os.getcwd()
    debug_dir = os.path.join(root, "logs", "debug")
    files = cleanup_old_files(debug_dir, logger=log)
    dirs = cleanup_empty_dirs(os.path.join(root, "logs"), logger=log)
    return {"debug_dir": debug_dir, "files_removed": files, "dirs_removed": dirs}


__all__ = ["cleanup_old_files", "cleanup_empty_dirs", "run_daily_cleanup"]
