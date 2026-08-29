"""日志封装：统一格式、按模块名命名，整行按等级着色。

用法::

    from shared.utils.logger import get_logger
    logger = get_logger("api.auth")

输出格式: ``2026-08-09 14:30:00 [INFO ] api.auth   auth.py:42 - 消息``
整行颜色：DEBUG 灰、INFO 绿、WARNING 黄、ERROR/CRITICAL 红。
非交互终端（重定向/管道）或设置 ``NO_COLOR`` 时自动关闭颜色。
"""

import logging
import os
import sys

# name 是并发任务的区分标识（task_1/task_2），filename:lineno 用来直接定位出问题的代码，
# 二者都要：只有 name 时看不出是哪个文件，只有文件名时并发日志混在一起分不清是哪条任务。
_FORMAT = "%(asctime)s [%(levelname)-5s] %(name)-10s %(filename)s:%(lineno)d - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

# ANSI 颜色码：按日志等级区分
_LEVEL_COLORS = {
    logging.DEBUG: "\033[90m",      # 灰
    logging.INFO: "\033[32m",       # 绿
    logging.WARNING: "\033[33m",    # 黄
    logging.ERROR: "\033[31m",      # 红
    logging.CRITICAL: "\033[1;31m",  # 亮红
}
_RESET = "\033[0m"

_configured = False


class _ColorFormatter(logging.Formatter):
    """给日志整行按等级着色，覆盖终端主题对普通文本的影响。"""

    def __init__(self, *args, enabled: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self._enabled = enabled

    def format(self, record: logging.LogRecord) -> str:
        if self._enabled:
            color = _LEVEL_COLORS.get(record.levelno)
            if color:
                return f"{color}{super().format(record)}{_RESET}"
        return super().format(record)


def _ensure_configured() -> None:
    """只配置一次根 logger。"""
    global _configured
    if _configured:
        return
    # 默认输出 ANSI 颜色（终端/IDE 均能解析）；设置 NO_COLOR 或重定向到文件时关闭
    use_color = os.environ.get("NO_COLOR") is None and sys.stderr.isatty()
    # WARNING/CRITICAL 比其他级别长两三个字符，会把后面的文件名列顶歪；截成 4 字后整份日志成列。
    logging.addLevelName(logging.WARNING, "WARN")
    logging.addLevelName(logging.CRITICAL, "CRIT")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_ColorFormatter(_FORMAT, datefmt=_DATEFMT, enabled=use_color))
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


if __name__ == "__main__":
    # 自测：直接运行本文件打印各等级日志，肉眼验证颜色。
    logger = get_logger("logger.demo")  # 先初始化（root 设为 INFO）
    logging.getLogger().setLevel(logging.DEBUG)  # 再放开 DEBUG 便于观察
    logger.debug("DEBUG  灰：这是调试信息")
    logger.info("INFO   绿：这是普通信息")
    logger.warning("WARNING 黄：这是警告")
    logger.error("ERROR  红：这是错误")
    logger.critical("CRITICAL 亮红：这是致命错误")
    print("---- 上面 5 行应分别显示 灰/绿/黄/红/亮红 ----")
