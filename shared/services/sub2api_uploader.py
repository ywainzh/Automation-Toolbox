"""Sub2API 生产节点自动上传：上传节点文件 + 轮询导入任务直至结束。

对应私密接口文档：
- POST /api/v1/admin/opencode/proxies/import （multipart 上传，异步返回任务）
- GET  /api/v1/admin/opencode/jobs/{job_id}  （查询导入任务状态）

安全约定（文档第 6 条）：日志只记录任务 ID、来源名称和汇总数量，
禁止记录请求头、API 密钥或节点文件中的代理账号密码。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from curl_cffi import requests
from curl_cffi.curl import CurlMime
from curl_cffi.requests.exceptions import RequestException

from shared.core.proxy import apply_proxies, resolve_proxies

# 任务结束状态
_JOB_TERMINAL = {"completed", "failed"}


class Sub2ApiUploadError(RuntimeError):
    """Sub2API 上传或任务轮询失败。"""


class Sub2ApiUploader:
    """负责节点文件上传与导入任务轮询。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 60.0,
        poll_interval: float = 5.0,
        proxy: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.proxy = str(proxy or "").strip()
        self.logger = logger or logging.getLogger(__name__)
        self._session = requests.Session(impersonate="chrome146")
        proxies = resolve_proxies(self.proxy)
        if proxies:
            apply_proxies(self._session, proxies)
        # 隐藏 API 密钥，日志不打印请求头
        self._headers = {"x-api-key": api_key}

    def upload_proxy_file(
        self,
        file_path: str | Path,
        *,
        source_name: str | None = None,
        expires_in_days: int | None = None,
    ) -> dict:
        """上传节点文件，返回任务信息（含 id）。

        注意：接口是"新建节点来源"，非覆盖更新；超时后不要盲目重试，
        应先查询任务状态（文档第 2、5 条）。
        """
        path = Path(file_path)
        if not path.is_file():
            raise Sub2ApiUploadError(f"节点文件不存在: {path}")

        form: dict[str, str] = {}
        if source_name:
            form["name"] = source_name
        if expires_in_days is not None:
            form["expires_in_days"] = str(expires_in_days)

        from shared.core.multipart import encode_multipart_file

        try:
            multipart = encode_multipart_file(
                field_name="file",
                file_path=str(path),
                filename=path.name,
                text_fields=form,
            )
            response = self._session.post(
                f"{self.base_url}/api/v1/admin/opencode/proxies/import",
                headers=self._headers,
                multipart=multipart,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json().get("data", {})
            job_id = data.get("id")
            if job_id is None:
                raise Sub2ApiUploadError(
                    f"上传响应缺少任务 id (status={response.status_code})"
                )
            # 日志只记来源名称与任务 ID，不含密钥/文件内容
            self.logger.info("节点文件已上传: 来源=%s, 任务ID=%s", source_name or path.name, job_id)
            return data
        except RequestException as e:
            raise Sub2ApiUploadError(f"上传请求失败: {e}") from e

    def wait_import_job(self, job_id, timeout: float | None = None) -> dict:
        """轮询导入任务直到结束，返回最终任务信息。

        任务可能 pending→running→completed/failed；completed 才返回，
        failed 抛异常。timeout=None 表示一直等到结束。
        """
        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + timeout
        while True:
            try:
                response = self._session.get(
                    f"{self.base_url}/api/v1/admin/opencode/jobs/{job_id}",
                    headers=self._headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                job = response.json().get("data", {})
            except RequestException as e:
                raise Sub2ApiUploadError(f"查询任务失败: {e}") from e

            status = job.get("status", "")
            if status == "completed":
                self.logger.info("导入任务完成: 任务ID=%s", job_id)
                self._log_summary(job)
                return job
            if status == "failed":
                msg = job.get("error_message") or "Sub2API 导入任务失败"
                self.logger.error("导入任务失败: 任务ID=%s, 原因=%s", job_id, msg)
                raise Sub2ApiUploadError(msg)

            if deadline is not None and time.monotonic() >= deadline:
                raise Sub2ApiUploadError(
                    f"等待导入任务超时(>{int(timeout)}s): 任务ID={job_id}"
                )

            self.logger.info(
                "等待导入任务(状态=%s): 任务ID=%s, 已处理 %s/%s",
                status,
                job_id,
                job.get("processed_nodes", 0),
                job.get("total_nodes", 0),
            )
            time.sleep(self.poll_interval)

    def _log_summary(self, job: dict) -> None:
        """汇总数量写入日志（文档允许记录汇总数量，不含账号密码）。"""
        total = job.get("total_nodes", 0)
        healthy = job.get("healthy_nodes", 0)
        self.logger.info(
            "导入汇总: 总节点=%s, 健康=%s, 重复=%s, 限流=%s, 失败=%s, 删除=%s",
            total,
            healthy,
            job.get("duplicate_nodes", 0),
            job.get("rate_limited_nodes", 0),
            job.get("failed_nodes", 0),
            job.get("deleted_nodes", 0),
        )
        # status=completed 只代表任务跑完了，不代表节点可用。全军覆没时若只
        # 打上面那行 INFO，读日志的人会以为导入成功，实际一个节点都没入池。
        if total and not healthy:
            self.logger.warning(
                "导入任务虽已完成，但 %s 个节点全部未通过 Sub2API 健康检查，"
                "本次没有任何节点入池；节点本身是否可用需另行验证%s",
                total,
                f"（服务端说明: {job['error_message']}）"
                if job.get("error_message")
                else "",
            )

    def close(self) -> None:
        self._session.close()
