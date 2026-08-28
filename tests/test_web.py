from __future__ import annotations

import tempfile
import unittest
import re
import zipfile
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


def _config_text(api_key: str = "top-secret-value", llm_key: str = "llm-secret-value") -> str:
    return f"""
server:
  host: 127.0.0.1
  port: 8000
  python: ""
common:
  timeout: 60
  proxy: ""
  tasks:
    max_global_running: 1
  sub2api:
    base_url: "https://sub2api.example.test"
    api_key: "{api_key}"
  email_verification:
    cloud_mail:
      api_base_url: "https://mail.example.test"
      admin_email: "admin@example.test"
      admin_password: "mail-secret-value"
      available_domains:
        - first.example.test
apps:
  proxyscrape:
    base_url: "https://legacy-proxy.example.test"
  bitdeer:
    llm:
      api_base: "https://llm.example.test"
      api_key: "{llm_key}"
      model: "legacy-model"
"""


class WebPagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "config.yaml"
        self.cfg_path.write_text(_config_text(), encoding="utf-8")
        self.db_path = self.root / "web.db"
        self.patches = [
            patch("web.config.DEFAULT_CONFIG_PATH", self.cfg_path),
            patch("web.db.DB_PATH", self.db_path),
        ]
        for p in self.patches:
            p.start()
        from web import db
        db.DB_PATH = self.db_path
        db.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_pages_return_200(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            for url in ["/", "/tasks/proxyscrape", "/tasks/bitdeer", "/tasks/proxyscrape/history", "/tasks/bitdeer/history", "/settings"]:
                with self.subTest(url=url):
                    resp = client.get(url)
                    self.assertEqual(resp.status_code, 200, resp.text[:200])

    def test_api_apps_lists_known_apps(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            resp = client.get("/api/apps")
        self.assertEqual(resp.status_code, 200)
        app_ids = {item["id"] for item in resp.json()}
        self.assertTrue({"bitdeer", "proxyscrape"}.issubset(app_ids))

    def test_settings_page_shows_local_admin_values(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            resp = client.get("/settings")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn("top-secret-value", html)
        self.assertIn("llm-secret-value", html)
        self.assertIn("运行设置", html)
        self.assertNotIn('type="password"', html)
        self.assertRegex(
            html,
            r'type="text"\s+name="common\.sub2api\.api_key"\s+value="top-secret-value"',
        )
        self.assertRegex(
            html,
            r'type="text"\s+name="apps\.bitdeer\.llm\.api_key"\s+value="llm-secret-value"',
        )
        self.assertRegex(
            html,
            r'type="text"\s+name="apps\.bitdeer\.llm\.model"\s+value="legacy-model"',
        )
        self.assertRegex(
            html,
            r'type="text"\s+name="common\.email_verification\.cloud_mail\.admin_password"\s+value="mail-secret-value"',
        )

    def test_settings_page_has_two_tabs_and_only_supported_fields(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            html = client.get("/settings").text

        self.assertIn('data-settings-tab="general"', html)
        self.assertIn('data-settings-tab="email"', html)
        self.assertEqual(html.count("通用配置"), 1)
        self.assertEqual(html.count("邮箱服务"), 1)
        for service in ["proxy", "llm", "email"]:
            self.assertIn(f'data-service-check="{service}"', html)
        for heading in ["基础设置", "代理设置", "Sub2API 设置", "LLM 设置", "Cloud Mail"]:
            self.assertIn(heading, html)
        for removed in ["监听地址", "监听端口", "浏览器指纹", "注册地址", "默认注册数量", "默认注册并发"]:
            self.assertNotIn(removed, html)
        for removed_hint in [
            "管理任务运行所需的网络、外部服务和邮箱连接。",
            "管理任务共用的网络与外部服务连接。",
            "所有自动化任务共用的请求参数。",
            "不使用固定代理时保持为空。",
            "供任务按次保存节点或导入账号。",
            "Bitdeer 验证码识别使用的模型服务连接。",
            "用于创建注册邮箱并获取验证码。",
        ]:
            self.assertNotIn(removed_hint, html)

    def test_settings_form_saves_nested_values(self):
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            response = client.post("/settings/save", data={
                "common.timeout": "45",
                "common.proxy": "http://127.0.0.1:7897",
                "common.sub2api.base_url": "https://sub2api-new.example.test",
                "common.sub2api.api_key": "new-admin-key",
                "apps.bitdeer.llm.api_base": "https://llm-new.example.test",
                "apps.bitdeer.llm.api_key": "new-llm-key",
                "apps.bitdeer.llm.model": "new-model",
                "common.email_verification.cloud_mail.api_base_url": "https://mail-new.example.test",
                "common.email_verification.cloud_mail.admin_email": "owner@example.test",
                "common.email_verification.cloud_mail.admin_password": "new-mail-password",
                "common.email_verification.cloud_mail.available_domains": "one.example.test\ntwo.example.test",
            })
        self.assertEqual(response.status_code, 200)
        saved = __import__("web.config", fromlist=["load_config"]).load_config()
        self.assertEqual(saved["common"]["timeout"], 45)
        self.assertEqual(saved["common"]["proxy"], "http://127.0.0.1:7897")
        self.assertEqual(saved["common"]["sub2api"]["api_key"], "new-admin-key")
        self.assertEqual(saved["apps"]["bitdeer"]["llm"]["api_key"], "new-llm-key")
        self.assertEqual(saved["apps"]["bitdeer"]["llm"]["model"], "new-model")
        self.assertEqual(
            saved["common"]["email_verification"]["cloud_mail"]["available_domains"],
            ["one.example.test", "two.example.test"],
        )
        self.assertEqual(saved["server"]["port"], 8000)

    def test_settings_service_check_endpoint_uses_submitted_values(self):
        web_app = __import__("web.app", fromlist=["app"])
        payload = {
            "apps.bitdeer.llm.api_base": "https://llm.example.test",
            "apps.bitdeer.llm.api_key": "submitted-secret",
            "apps.bitdeer.llm.model": "submitted-model",
        }
        check = AsyncMock(return_value={"ok": True, "message": "LLM 服务正常"})
        with (
            patch.object(web_app.service_checks, "check_service", new=check),
            TestClient(web_app.app) as client,
        ):
            response = client.post("/api/settings/test/llm", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "message": "LLM 服务正常"})
        self.assertNotIn("submitted-secret", response.text)
        check.assert_awaited_once_with("llm", payload)

    def test_task_optional_credentials_start_blank_and_disable_autofill(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            for app_id in ["proxyscrape", "bitdeer"]:
                with self.subTest(app_id=app_id):
                    html = client.get(f"/tasks/{app_id}").text
                    self.assertIn('autocomplete="off"', html)
                    self.assertIn('data-field-name="password"', html)
                    self.assertIn('autocomplete="new-password"', html)
                    self.assertIsNone(re.search(r'<input[^>]+\sname="email"', html))
                    self.assertIsNone(re.search(r'<input[^>]+\sname="password"', html))
                    self.assertNotIn('data-field-name="email"', html)
                    self.assertRegex(html, r'data-field-name="password"[^>]+value=""')

    def test_bitdeer_sub2api_preference_defaults_checked_and_persists(self):
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            initial_html = client.get("/tasks/bitdeer").text
            initial_input = re.search(
                r'<input[^>]+data-field-name="import_sub2api"[^>]*>',
                initial_html,
            )
            self.assertIsNotNone(initial_input)
            self.assertIn("checked", initial_input.group(0))

            disabled = client.post(
                "/api/tasks/bitdeer/preferences",
                json={"field": "import_sub2api", "value": False},
            )
            self.assertEqual(disabled.status_code, 200, disabled.text)
            disabled_html = client.get("/tasks/bitdeer").text
            disabled_input = re.search(
                r'<input[^>]+data-field-name="import_sub2api"[^>]*>',
                disabled_html,
            )
            self.assertNotIn("checked", disabled_input.group(0))

            enabled = client.post(
                "/api/tasks/bitdeer/preferences",
                json={"field": "import_sub2api", "value": True},
            )
            self.assertEqual(enabled.status_code, 200, enabled.text)

        saved = __import__("web.config", fromlist=["load_config"]).load_config()
        self.assertIs(saved["apps"]["bitdeer"]["sub2api_account"]["enabled"], True)

    def test_proxyscrape_sub2api_preference_defaults_checked_and_persists(self):
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            initial_input = re.search(
                r'<input[^>]+data-field-name="save_sub2api"[^>]*>',
                client.get("/tasks/proxyscrape").text,
            )
            self.assertIsNotNone(initial_input)
            self.assertIn("checked", initial_input.group(0))

            disabled = client.post(
                "/api/tasks/proxyscrape/preferences",
                json={"field": "save_sub2api", "value": False},
            )
            self.assertEqual(disabled.status_code, 200, disabled.text)
            disabled_input = re.search(
                r'<input[^>]+data-field-name="save_sub2api"[^>]*>',
                client.get("/tasks/proxyscrape").text,
            )
            self.assertNotIn("checked", disabled_input.group(0))

            enabled = client.post(
                "/api/tasks/proxyscrape/preferences",
                json={"field": "save_sub2api", "value": True},
            )
            self.assertEqual(enabled.status_code, 200, enabled.text)

    def test_task_run_parameters_persist_for_both_apps(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            bitdeer = client.post(
                "/api/tasks/bitdeer/preferences",
                json={"field": "count", "value": "4"},
            )
            proxyscrape = client.post(
                "/api/tasks/proxyscrape/preferences",
                json={"field": "proxy_file", "value": "data/proxies.txt"},
            )
            self.assertEqual(bitdeer.status_code, 200, bitdeer.text)
            self.assertEqual(proxyscrape.status_code, 200, proxyscrape.text)
            self.assertRegex(
                client.get("/tasks/bitdeer").text,
                r'data-field-name="count"[^>]+value="4"',
            )
            self.assertRegex(
                client.get("/tasks/proxyscrape").text,
                r'data-field-name="proxy_file"[^>]+value="data/proxies.txt"',
            )

    def test_task_preference_endpoint_rejects_credentials(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            response = client.post(
                "/api/tasks/bitdeer/preferences",
                json={"field": "password", "value": "must-not-persist"},
            )
        self.assertEqual(response.status_code, 400)

    def test_task_page_uses_compact_console_layout_and_three_recent_jobs(self):
        from web import db

        for index in range(5):
            db.create_job(f"job{index}", "bitdeer", "python run_bitdeer.py", str(self.root / f"job{index}.log"))
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            html = client.get("/tasks/bitdeer").text

        self.assertIn('class="panel task-run-panel"', html)
        self.assertIn('id="task-logs"', html)
        self.assertIn("查看更多", html)
        self.assertIn('/tasks/bitdeer/history', html)
        self.assertEqual(html.count('class="job-link"'), 3)
        self.assertNotIn("运行提示", html)
        self.assertNotIn("本次运行仅覆盖下方字段", html)

    def test_history_page_has_download_all_action(self):
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            html = client.get("/tasks/proxyscrape/history").text
        self.assertIn("运行历史", html)
        self.assertIn("下载全部", html)
        self.assertIn('aria-disabled="true"', html)


class WebJobsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "config.yaml"
        self.cfg_path.write_text(_config_text(), encoding="utf-8")
        self.db_path = self.root / "web.db"
        self.log_path = self.root / "job.log"
        self.patches = [
            patch("web.config.DEFAULT_CONFIG_PATH", self.cfg_path),
            patch("web.db.DB_PATH", self.db_path),
        ]
        for p in self.patches:
            p.start()
        from web import db
        db.DB_PATH = self.db_path
        db.init_db()
        self.db = db

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    class _FakeManager:
        def __init__(self):
            self.enqueued = []

        def enqueue(self, job_id, cmd, log_path):
            self.enqueued.append((job_id, cmd, log_path))

        async def cancel(self, job_id):
            from web import db
            db.update_job(job_id, status="cancelled", finished_at="2026-08-27T00:00:00+00:00", summary="已取消")
            return True

    def test_run_accepts_form_fields_and_creates_job(self):
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            fake = self._FakeManager()
            web_app.manager = fake
            resp = client.post("/api/tasks/proxyscrape/run", json={"fields": {"count": "1"}})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertIn("job_id", data)
        job = self.db.get_job(data["job_id"])
        self.assertIsNotNone(job)
        self.assertEqual(job["app_id"], "proxyscrape")
        self.assertEqual(job["status"], "waiting")
        self.assertEqual(len(fake.enqueued), 1)
        cmd = fake.enqueued[0][1]
        self.assertIn("--output-dir", cmd)
        artifact_dir = Path(cmd[cmd.index("--output-dir") + 1])
        self.assertEqual(artifact_dir.name, data["job_id"])
        self.assertEqual(artifact_dir.parent.name, "jobs")

    def test_build_command_omits_blank_optional_credentials(self):
        from web.config import build_command

        cfg = __import__("web.config", fromlist=["load_config"]).load_config()
        cmd = build_command("proxyscrape", {"count": "1", "password": ""}, cfg)
        self.assertNotIn("--email", cmd)
        self.assertNotIn("--password", cmd)

    def test_sub2api_runtime_switches_emit_explicit_flags(self):
        from web.config import build_command

        cfg = __import__("web.config", fromlist=["load_config"]).load_config()
        self.assertIn(
            "--save-sub2api",
            build_command("proxyscrape", {"save_sub2api": True}, cfg),
        )
        self.assertIn(
            "--no-save-sub2api",
            build_command("proxyscrape", {"save_sub2api": False}, cfg),
        )
        self.assertIn(
            "--import-sub2api",
            build_command("bitdeer", {"import_sub2api": True}, cfg),
        )
        self.assertIn(
            "--no-import-sub2api",
            build_command("bitdeer", {"import_sub2api": False}, cfg),
        )

    def test_enabled_sub2api_requires_connection_settings(self):
        from web.config import build_command, load_config

        cfg = load_config()
        cfg["common"]["sub2api"]["api_key"] = ""
        with self.assertRaisesRegex(ValueError, "Sub2API 管理密钥"):
            build_command("proxyscrape", {"save_sub2api": True}, cfg)

    def test_logs_are_incremental(self):
        self.db.create_job("job1", "proxyscrape", "python run_proxyscrape.py", str(self.log_path))
        self.log_path.write_text("line1\nline2\nline3\n", encoding="utf-8")
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            web_app.manager = self._FakeManager()
            first = client.get("/api/jobs/job1/logs?offset=0").json()
            second = client.get(f"/api/jobs/job1/logs?offset={first['offset']}").json()
        self.assertEqual(first["content"], "line1\nline2\nline3")
        self.assertEqual(first["offset"], 3)
        self.assertEqual(first["status"], "waiting")
        self.assertEqual(second["content"], "")
        self.assertEqual(second["offset"], 3)

    def test_cancel_updates_job(self):
        self.db.create_job("job1", "proxyscrape", "python run_proxyscrape.py", str(self.log_path))
        web_app = __import__("web.app", fromlist=["app"])
        with TestClient(web_app.app) as client:
            web_app.manager = self._FakeManager()
            resp = client.post("/api/jobs/job1/cancel")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.db.get_job("job1")["status"], "cancelled")

    def test_download_single_job_artifacts(self):
        from web import config as web_config

        artifact_root = self.root / "artifacts" / "jobs"
        job_dir = artifact_root / "job1" / "0827"
        job_dir.mkdir(parents=True)
        (job_dir / "accounts.txt").write_text("account-one\n", encoding="utf-8")
        self.db.create_job("job1", "bitdeer", "python run_bitdeer.py", str(self.log_path))
        with (
            patch.object(web_config, "ARTIFACT_JOBS_DIR", artifact_root),
            TestClient(__import__("web.app", fromlist=["app"]).app) as client,
        ):
            response = client.get("/api/jobs/job1/artifacts/download")
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["content-disposition"])
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            self.assertEqual(archive.namelist(), ["0827/accounts.txt"])

    def test_download_all_artifacts_is_scoped_to_app(self):
        from web import config as web_config

        artifact_root = self.root / "artifacts" / "jobs"
        for job_id, app_id, content in [
            ("proxy-job", "proxyscrape", "proxy"),
            ("bit-job", "bitdeer", "bitdeer"),
        ]:
            job_dir = artifact_root / job_id
            job_dir.mkdir(parents=True)
            (job_dir / "result.txt").write_text(content, encoding="utf-8")
            self.db.create_job(job_id, app_id, "python task.py", str(self.root / f"{job_id}.log"))
        with (
            patch.object(web_config, "ARTIFACT_JOBS_DIR", artifact_root),
            TestClient(__import__("web.app", fromlist=["app"]).app) as client,
        ):
            response = client.get("/api/tasks/proxyscrape/artifacts/download")
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            self.assertEqual(archive.namelist(), ["proxy-job/result.txt"])

    def test_download_returns_404_when_job_has_no_artifacts(self):
        self.db.create_job("job1", "bitdeer", "python run_bitdeer.py", str(self.log_path))
        with TestClient(__import__("web.app", fromlist=["app"]).app) as client:
            response = client.get("/api/jobs/job1/artifacts/download")
        self.assertEqual(response.status_code, 404)


class TaskManagerLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_if_slot_waits_until_below_max(self):
        from web.task_manager import TaskManager

        run_one = AsyncMock(return_value=None)
        manager = TaskManager(max_global_running=1)
        with (
            patch.object(manager, "_run_one", new=run_one),
            patch("web.db.running_count", side_effect=[2, 1, 0]),
        ):
            await manager._run_if_slot({"job_id": "job1", "cmd": [], "log_path": "/tmp/job.log"})
        run_one.assert_awaited_once()


class CliSub2ApiSwitchTests(unittest.TestCase):
    def test_proxyscrape_switch_is_tri_state(self):
        from run_proxyscrape import _parser

        self.assertIsNone(_parser().parse_args([]).save_sub2api)
        self.assertTrue(_parser().parse_args(["--save-sub2api"]).save_sub2api)
        self.assertFalse(_parser().parse_args(["--no-save-sub2api"]).save_sub2api)

    def test_bitdeer_switch_is_tri_state(self):
        from run_bitdeer import _parser

        self.assertIsNone(_parser().parse_args([]).import_sub2api)
        self.assertTrue(_parser().parse_args(["--import-sub2api"]).import_sub2api)
        self.assertFalse(_parser().parse_args(["--no-import-sub2api"]).import_sub2api)

    def test_proxyscrape_switch_overrides_runtime_config(self):
        import run_proxyscrape

        for flag, expected in [("--save-sub2api", True), ("--no-save-sub2api", False)]:
            with self.subTest(flag=flag):
                cfg = {"common": {"sub2api": {"enabled": not expected}}, "apps": {"proxyscrape": {}}}
                with (
                    patch.object(run_proxyscrape, "load_yaml", return_value=cfg),
                    patch.object(run_proxyscrape, "write_flat_config", return_value=Path("runtime.yaml")) as write,
                    patch("apps.proxyscrape.main.main", return_value=0),
                ):
                    self.assertEqual(run_proxyscrape.main([flag]), 0)
                self.assertIs(write.call_args.args[0]["common"]["sub2api"]["enabled"], expected)

    def test_bitdeer_switch_overrides_runtime_config(self):
        import run_bitdeer

        for flag, expected in [("--import-sub2api", True), ("--no-import-sub2api", False)]:
            with self.subTest(flag=flag):
                cfg = {
                    "common": {},
                    "apps": {"bitdeer": {"defaults": {}, "sub2api_account": {"enabled": not expected}}},
                }
                with (
                    patch.object(run_bitdeer, "load_yaml", return_value=cfg),
                    patch.object(run_bitdeer, "write_flat_config", return_value=Path("runtime.yaml")) as write,
                    patch("apps.bitdeer.main.main", return_value=0),
                ):
                    self.assertEqual(run_bitdeer.main([flag]), 0)
                self.assertIs(write.call_args.args[0]["apps"]["bitdeer"]["sub2api_account"]["enabled"], expected)

    def test_web_output_dir_uses_job_scoped_runtime_config(self):
        import run_bitdeer
        import run_proxyscrape

        cases = [
            (run_proxyscrape, "proxyscrape", "apps.proxyscrape.output.dir"),
            (run_bitdeer, "bitdeer", "apps.bitdeer.output.dir"),
        ]
        for module, app_id, _ in cases:
            with self.subTest(app_id=app_id):
                output_dir = Path("data/artifacts/jobs/job-123")
                cfg = {"common": {}, "apps": {app_id: {"defaults": {}}}}
                legacy_target = f"apps.{app_id}.main.main"
                with (
                    patch.object(module, "load_yaml", return_value=cfg),
                    patch.object(module, "write_flat_config", return_value=Path("runtime.yaml")) as write,
                    patch(legacy_target, return_value=0),
                ):
                    self.assertEqual(module.main(["--output-dir", str(output_dir)]), 0)
                self.assertEqual(write.call_args.kwargs["path"].parts[-3:], ("jobs", "job-123", f"{app_id}.yaml"))
                self.assertEqual(
                    write.call_args.args[0]["apps"][app_id]["output"]["dir"],
                    str(output_dir.resolve()),
                )


if __name__ == "__main__":
    unittest.main()
