"""子任务进度上报：Web 控制台识别 ##PROGRESS## 行并渲染计数徽标。

用法::

    progress = RunProgress(total=count)
    progress.mark_started()      # 子任务启动
    progress.mark_finished(ok)  # 子任务结束（成功/失败）

每次计数变化向 stdout 输出一行::

    ##PROGRESS## {"total": 5, "started": 3, "succeeded": 1, "failed": 0}

Web 端（web/static/log-tail.js）会把这些行从日志流里摘出，用于在
「实时日志」标题栏显示 启动/进行中/成功/失败 计数；行本身不显示。
仅当环境变量 AUTOMATION_PROGRESS=1（由 Web 调度器注入）时才输出，
独立跑脚本时终端保持干净。
"""
from __future__ import annotations

import json
import os
import threading

MARKER = "##PROGRESS##"


class RunProgress:
    """线程安全的子任务计数器，按需向 stdout 输出进度标记行。"""

    def __init__(self, total: int):
        self._total = max(0, int(total))
        self._lock = threading.Lock()
        self._started = 0
        self._succeeded = 0
        self._failed = 0
        self._enabled = os.environ.get("AUTOMATION_PROGRESS") == "1"

    def mark_started(self) -> None:
        with self._lock:
            self._started += 1
            self._emit()

    def mark_finished(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self._succeeded += 1
            else:
                self._failed += 1
            self._emit()

    def _emit(self) -> None:
        if not self._enabled:
            return
        payload = json.dumps(
            {
                "total": self._total,
                "started": self._started,
                "succeeded": self._succeeded,
                "failed": self._failed,
            },
            ensure_ascii=False,
        )
        print(f"{MARKER} {payload}", flush=True)