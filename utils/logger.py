"""日志封装：统一格式、按模块名命名。

用法::

    from utils.logger import get_logger
    logger = get_logger("api.auth")

输出格式: ``2026-08-09 14:30:00 [INFO ] api.auth - 消息``
"""

import logging
import sys

_FORMAT = "%(asctime)s [%(levelname)-5s] %(name)s - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_configured = False


def _ensure_configured() -> None:
    """只配置一次根 logger。"""
    global _configured
    if _configured:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # 避免第三方库刷屏
    for noisy in ("curl_cffi", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


def get_logger(name: str) -> logging.Logger:
    """返回按 name 命名、格式统一的 logger。"""
    _ensure_configured()
    return logging.getLogger(name)
