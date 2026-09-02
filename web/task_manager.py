"""Run automation task entrypoints as isolated subprocesses."""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Any

from web import db

ROOT = Path(__file__).resolve().parents[1]


class TaskManager:
    def __init__(self, python: str | None = None, max_global_running: int = 1):
        self.python = python or sys.executable
        self.max_global_running = max(1, int(max_global_running or 1))
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._running: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()
        self._workers: set[asyncio.Task] = set()

    async def start_consumer(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if item["job_id"] in self._cancelled or db.get_job(item["job_id"])["status"] == "cancelled":
                    continue
                while len(self._workers) >= self.max_global_running:
                    done, _ = await asyncio.wait(self._workers, return_when=asyncio.FIRST_COMPLETED)
                    self._workers.difference_update(done)
                worker = asyncio.create_task(self._run_if_slot(item))
                self._workers.add(worker)
            except Exception as exc:
                db.update_job(item["job_id"], status="failed", summary=f"启动失败: {exc}", finished_at=_now())
            finally:
                self._queue.task_done()

    def enqueue(self, job_id: str, cmd: list[str], log_path: Path) -> None:
        self._queue.put_nowait({"job_id": job_id, "cmd": cmd, "log_path": str(log_path)})

    async def _run_if_slot(self, item: dict[str, Any]) -> None:
        if item["job_id"] in self._cancelled:
            return
        await self._run_one(item["job_id"], item["cmd"], Path(item["log_path"]))

    async def _run_one(self, job_id: str, cmd: list[str], log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        db.update_job(job_id, status="running", started_at=_now())
        kwargs: dict[str, Any] = {
            "cwd": ROOT,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": {
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                # 任务 stdout 通过管道回传给 Web；关闭缓冲才能实时显示日志。
                "PYTHONUNBUFFERED": "1",
                # 开启子任务进度标记上报（##PROGRESS## 行，Web 终端会摘出渲染计数）。
                "AUTOMATION_PROGRESS": "1",
            },
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(signal, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        else:
            kwargs["start_new_session"] = True
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        self._running[job_id] = proc
        with log_path.open("ab") as log:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.readline()
                if not chunk:
                    break
                log.write(chunk)
                log.flush()
            code = await proc.wait()
        self._running.pop(job_id, None)
        if db.get_job(job_id) and db.get_job(job_id)["status"] == "cancelled":
            return
        status = "succeeded" if code == 0 else "failed"
        db.update_job(
            job_id,
            status=status,
            exit_code=code,
            summary=f"退出码 {code}" if code else "完成",
            finished_at=_now(),
        )

    async def cancel(self, job_id: str) -> bool:
        proc = self._running.get(job_id)
        if proc is not None and proc.returncode is None:
            self._cancelled.add(job_id)
            if os.name == "nt":
                import subprocess
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
            self._running.pop(job_id, None)
            db.update_job(job_id, status="cancelled", finished_at=_now(), summary="已取消")
            return True
        job = db.get_job(job_id)
        if job and job["status"] == "waiting":
            self._cancelled.add(job_id)
            db.update_job(job_id, status="cancelled", finished_at=_now(), summary="已取消")
            return True
        return False


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
