from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shared.services.sub2api_uploader import Sub2ApiUploadError, Sub2ApiUploader


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class FakeSession:
    """记录请求的伪 Session，不真正发网络请求。"""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def post(self, *args, **kwargs):
        self.requests.append(("POST", args, kwargs))
        return self.responses.pop(0)

    def get(self, *args, **kwargs):
        self.requests.append(("GET", args, kwargs))
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


class Sub2ApiUploaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "nodes.txt"
        self.file.write_text(
            "http://u:p@1.2.3.4:80\nhttps://u:p@5.6.7.8:443\n",
            encoding="utf-8",
        )
        self.uploader = Sub2ApiUploader(
            base_url="https://sub2api.example",
            api_key="test-admin-key",
            timeout=5,
            poll_interval=0.01,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_upload_returns_job_with_id(self) -> None:
        fake = FakeSession([FakeResponse({"data": {"id": 42}})])
        with patch.object(self.uploader, "_session", fake):
            job = self.uploader.upload_proxy_file(self.file, source_name="acc-ts")
        self.assertEqual(job["id"], 42)
        # 请求头携带 x-api-key
        headers = fake.requests[0][2]["headers"]
        self.assertEqual(headers["x-api-key"], "test-admin-key")
        # multipart 文件字段
        multipart = fake.requests[0][2]["multipart"]
        self.assertIsNotNone(multipart)

    def test_upload_missing_file_raises(self) -> None:
        with self.assertRaises(Sub2ApiUploadError):
            self.uploader.upload_proxy_file(
                self.tmp.name + "/nope.txt", source_name="x"
            )

    def test_wait_job_polls_until_completed(self) -> None:
        # 两次 running，一次 completed
        fake = FakeSession(
            [
                FakeResponse({"data": {"id": 42, "status": "running",
                                       "processed_nodes": 1, "total_nodes": 5}}),
                FakeResponse({"data": {"id": 42, "status": "running",
                                       "processed_nodes": 3, "total_nodes": 5}}),
                FakeResponse({"data": {"id": 42, "status": "completed",
                                       "total_nodes": 5, "healthy_nodes": 4,
                                       "duplicate_nodes": 1, "failed_nodes": 0,
                                       "deleted_nodes": 0, "rate_limited_nodes": 0}}),
            ]
        )
        with patch.object(self.uploader, "_session", fake):
            job = self.uploader.wait_import_job(42)
        self.assertEqual(job["status"], "completed")
        # 至少查询了 3 次
        self.assertGreaterEqual(len(fake.requests), 3)

    def test_zero_healthy_nodes_warns_even_though_job_completed(self) -> None:
        """status=completed 但一个节点都没入池时必须告警。

        实测遇到过总节点=100/健康=0/失败=100 却只打 INFO 汇总的情况，
        读日志的人会当成导入成功。
        """
        fake = FakeSession(
            [
                FakeResponse({"data": {"id": 61, "status": "completed",
                                       "total_nodes": 100, "healthy_nodes": 0,
                                       "duplicate_nodes": 0, "failed_nodes": 100,
                                       "deleted_nodes": 0,
                                       "rate_limited_nodes": 0}}),
            ]
        )
        with patch.object(self.uploader, "_session", fake):
            with self.assertLogs(self.uploader.logger, level="WARNING") as logs:
                self.uploader.wait_import_job(61)
        self.assertIn("全部未通过", "".join(logs.output))

    def test_all_healthy_does_not_warn(self) -> None:
        fake = FakeSession(
            [
                FakeResponse({"data": {"id": 62, "status": "completed",
                                       "total_nodes": 5, "healthy_nodes": 5,
                                       "duplicate_nodes": 0, "failed_nodes": 0,
                                       "deleted_nodes": 0,
                                       "rate_limited_nodes": 0}}),
            ]
        )
        with patch.object(self.uploader, "_session", fake):
            with self.assertNoLogs(self.uploader.logger, level="WARNING"):
                self.uploader.wait_import_job(62)

    def test_wait_job_failed_raises(self) -> None:
        fake = FakeSession(
            [
                FakeResponse({"data": {"id": 42, "status": "running",
                                       "processed_nodes": 1, "total_nodes": 5}}),
                FakeResponse({"data": {"id": 42, "status": "failed",
                                       "error_message": "探测超时"}}),
            ]
        )
        with patch.object(self.uploader, "_session", fake):
            with self.assertRaises(Sub2ApiUploadError) as cm:
                self.uploader.wait_import_job(42)
        self.assertIn("探测超时", str(cm.exception))

    def test_wait_job_timeout_raises(self) -> None:
        # 永远 pending，超时 0.05s 应触发
        fake = FakeSession(
            [
                FakeResponse({"data": {"id": 42, "status": "pending",
                                       "processed_nodes": 0, "total_nodes": 5}})
                for _ in range(1000)
            ]
        )
        with patch.object(self.uploader, "_session", fake):
            with self.assertRaises(Sub2ApiUploadError):
                self.uploader.wait_import_job(42, timeout=0.05)

    def test_close_closes_session(self) -> None:
        fake = FakeSession([])
        with patch.object(self.uploader, "_session", fake):
            self.uploader.close()
        self.assertTrue(getattr(fake, "closed", False))


if __name__ == "__main__":
    unittest.main()
