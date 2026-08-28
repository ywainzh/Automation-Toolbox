from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shared.models.account import Account, RegistrationResult, SubAccount


def _registration(email: str) -> RegistrationResult:
    return RegistrationResult(
        access_token=f"token-{email}",
        token_type="Bearer",
        expires_in=3600,
        user=Account(
            id=f"uid-{email.split('@')[0]}",
            email=email,
            email_verified=True,
            subaccounts=[
                SubAccount(
                    account_id=f"acc-{email.split('@')[0]}",
                    account_type="premium",
                    label="",
                )
            ],
        ),
    )


class FakeSession:
    def request(self, **kwargs):
        raise AssertionError("不应真正发出网络请求")

    def close(self):
        pass


class MainCountTests(unittest.TestCase):
    """--count 多轮注册：邮箱池状态迁移、密码保存、汇总统计。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pool_file = self.root / "email_pool.json"

        # 预置邮箱池：2 个 unused
        self.pool_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "updated_at": "2026-08-09T00:00:00Z",
                    "emails": [
                        {
                            "email": "a@outlook.com",
                            "primary": "a@outlook.com",
                            "source": "microsoft",
                            "status": "unused",
                            "failure_count": 0,
                            "created_at": "2026-08-09T00:00:00Z",
                            "used_at": None,
                            "last_error": "",
                        },
                        {
                            "email": "b@outlook.com",
                            "primary": "b@outlook.com",
                            "source": "microsoft",
                            "status": "unused",
                            "failure_count": 0,
                            "created_at": "2026-08-09T00:00:00Z",
                            "used_at": None,
                            "last_error": "",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        self.cfg = self.root / "config.yaml"
        self.cfg.write_text(
            f"""
base_url: https://example.test
impersonate: chrome116
timeout: 5
retries: 1
backoff: 0
proxy_pool:
  enabled: false
email:
  prefix: dylan
  domain: "0222999.xyz"
password:
  min_length: 16
  include_special: true
turnstile:
  provider: mock
  manual_token: "fake-turnstile-token"
email_verification:
  provider: microsoft
  manual_code: "fake-code"
  microsoft:
    base_url: https://mail.example.test
    api_key: "test-key"
    pool_file: {self.pool_file}
    fetch_on_start: false
    min_unused: 1
    max_failures: 2
flow:
  reset_code_if_needed: false
output:
  dir: ""
""",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_main(self, *argv: str, count: int | None = None) -> int:
        from unittest.mock import MagicMock

        import apps.proxyscrape.main as main_mod
        from shared.core.client import ApiClient
        from apps.proxyscrape.core.mail_http import MailHttpClient
        from apps.proxyscrape.services.register_flow import RegisterFlow

        def fake_run(flow_self, *, email, password):
            return MagicMock(
                registration=_registration(email),
                overview=MagicMock(key="k", is_trial=True, max_connections=5, bandwidth=100),
                account_id=f"acc-{email.split('@')[0]}",
                proxies=[],
                accounts_summary=[],
            )

        with (
            patch.object(ApiClient, "_build_session", return_value=FakeSession()),
            patch.object(MailHttpClient, "_build_session", return_value=FakeSession()),
            patch.object(RegisterFlow, "run", autospec=True, side_effect=fake_run),
            patch.object(main_mod.time, "sleep", return_value=None),
        ):
            return main_mod.main(argv, count=count)

    def _read_pool(self) -> list[dict]:
        with open(self.pool_file, encoding="utf-8") as f:
            return json.load(f)["emails"]

    def test_count_runs_multiple_registrations_and_marks_used(self) -> None:
        code = self._run_main(
            "--config", str(self.cfg), "--count", "2", "--turnstile-token", "t", "--verify-code", "c"
        )
        self.assertEqual(code, 0)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")
        self.assertEqual(entries["b@outlook.com"]["status"], "used")
        # 每轮注册密码均已保存
        self.assertTrue(entries["a@outlook.com"].get("password"))
        self.assertTrue(entries["b@outlook.com"].get("password"))

    def test_count_beyond_pool_fails_and_reports(self) -> None:
        code = self._run_main(
            "--config", str(self.cfg), "--count", "3", "--turnstile-token", "t", "--verify-code", "c"
        )
        # 池只有 2 个未用邮箱，第 3 轮取不到邮箱 -> 返回非 0
        self.assertEqual(code, 1)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")
        self.assertEqual(entries["b@outlook.com"]["status"], "used")

    def test_each_success_saves_password(self) -> None:
        self._run_main(
            "--config", str(self.cfg), "--count", "2", "--turnstile-token", "t", "--verify-code", "c"
        )
        entries = {e["email"]: e for e in self._read_pool()}
        for e in entries.values():
            if e["status"] == "used":
                self.assertTrue(e.get("password"))

    def test_failure_marks_failed_and_continues(self) -> None:
        import apps.proxyscrape.main as main_mod
        from shared.core.client import ApiClient
        from apps.proxyscrape.core.mail_http import MailHttpClient
        from apps.proxyscrape.services.register_flow import RegisterFlow

        calls = {"n": 0}

        def fake_run(flow_self, *, email, password):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return _run_result(email)

        def _run_result(email):
            from unittest.mock import MagicMock

            return MagicMock(
                registration=_registration(email),
                overview=MagicMock(key="k", is_trial=True, max_connections=5, bandwidth=100),
                account_id=f"acc-{email.split('@')[0]}",
                proxies=[],
                accounts_summary=[],
            )

        with (
            patch.object(ApiClient, "_build_session", return_value=FakeSession()),
            patch.object(MailHttpClient, "_build_session", return_value=FakeSession()),
            patch.object(RegisterFlow, "run", autospec=True, side_effect=fake_run),
            patch.object(main_mod.time, "sleep", return_value=None),
        ):
            code = main_mod.main(
                ["--config", str(self.cfg), "--count", "2", "--turnstile-token", "t", "--verify-code", "c"]
            )
        self.assertEqual(code, 1)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "failed")
        self.assertEqual(entries["a@outlook.com"]["failure_count"], 1)
        self.assertEqual(entries["b@outlook.com"]["status"], "used")

    def test_email_arg_uses_same_email(self) -> None:
        self._run_main(
            "--config", str(self.cfg), "--count", "2", "--email", "fixed@0222999.xyz",
            "--turnstile-token", "t", "--verify-code", "c",
        )
        # 池未使用，email_pool.json 不应被改写
        entries = self._read_pool()
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e["status"] == "unused" for e in entries))

    def test_count_keyword_runs_n_times(self) -> None:
        # 模拟文件末尾 if __name__ == "__main__": sys.exit(main(count=2))
        code = self._run_main(
            "--config", str(self.cfg), "--turnstile-token", "t", "--verify-code", "c",
            count=2,
        )
        self.assertEqual(code, 0)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")
        self.assertEqual(entries["b@outlook.com"]["status"], "used")

    def test_cli_count_overrides_keyword(self) -> None:
        # 命令行 --count 2 优先于 main(count=1)：两个邮箱都注册
        code = self._run_main(
            "--config", str(self.cfg), "--count", "2",
            "--turnstile-token", "t", "--verify-code", "c",
            count=1,
        )
        self.assertEqual(code, 0)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")
        self.assertEqual(entries["b@outlook.com"]["status"], "used")

    def test_default_count_is_one(self) -> None:
        # 不带 count 参数、不带 --count：只注册 1 次
        code = self._run_main(
            "--config", str(self.cfg), "--turnstile-token", "t", "--verify-code", "c",
        )
        self.assertEqual(code, 0)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")
        self.assertEqual(entries["b@outlook.com"]["status"], "unused")


class Sub2ApiMainTests(unittest.TestCase):
    """main 接入 Sub2API 上传+轮询流程。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pool_file = self.root / "email_pool.json"
        self.pool_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "emails": [
                        {
                            "email": "a@outlook.com",
                            "primary": "a@outlook.com",
                            "source": "microsoft",
                            "status": "unused",
                            "failure_count": 0,
                            "created_at": "2026-08-09T00:00:00Z",
                            "used_at": None,
                            "last_error": "",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.cfg = self.root / "config.yaml"
        self.cfg.write_text(
            f"""
base_url: https://example.test
impersonate: chrome116
timeout: 5
retries: 1
backoff: 0
proxy_pool:
  enabled: false
email:
  prefix: dylan
  domain: "0222999.xyz"
password:
  min_length: 16
  include_special: true
turnstile:
  provider: mock
  manual_token: "fake-token"
email_verification:
  provider: microsoft
  manual_code: "fake-code"
  microsoft:
    base_url: https://mail.example.test
    api_key: "test-key"
    pool_file: {self.pool_file}
    fetch_on_start: false
    min_unused: 1
    max_failures: 2
flow:
  reset_code_if_needed: false
output:
  dir: {self.root / "output"}
sub2api:
  enabled: true
  base_url: https://sub2api.example
  api_key: admin-test-key
  timeout: 5
  poll_interval: 0.01
  poll_timeout: 30
  expires_in_days: 7
""",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _read_pool(self) -> list[dict]:
        with open(self.pool_file, encoding="utf-8") as f:
            return json.load(f)["emails"]

    def _run(self, uploader) -> int:
        import apps.proxyscrape.main as main_mod
        from shared.core.client import ApiClient
        from apps.proxyscrape.core.mail_http import MailHttpClient
        from apps.proxyscrape.services.register_flow import RegisterFlow

        def fake_run(flow_self, *, email, password):
            from unittest.mock import MagicMock

            return MagicMock(
                registration=_registration(email),
                overview=MagicMock(key="k", is_trial=True, max_connections=5, bandwidth=100),
                account_id=f"acc-{email.split('@')[0]}",
                proxies=[MagicMock(url="http://u:p@1.2.3.4:80")],
                accounts_summary=[],
            )

        with (
            patch.object(ApiClient, "_build_session", return_value=FakeSession()),
            patch.object(MailHttpClient, "_build_session", return_value=FakeSession()),
            patch.object(RegisterFlow, "run", autospec=True, side_effect=fake_run),
            patch.object(main_mod.time, "sleep", return_value=None),
            patch("apps.proxyscrape.main._build_sub2api_uploader", return_value=uploader),
        ):
            return main_mod.main(
                ["--config", str(self.cfg), "--turnstile-token", "t", "--verify-code", "c"]
            )

    def test_upload_and_wait_called_on_success(self) -> None:
        calls = []

        class FakeUploader:
            def __init__(self, **kw):
                calls.append(("init", kw.get("api_key")))

            def upload_proxy_file(self, file_path, *, source_name=None, expires_in_days=None):
                calls.append(("upload", Path(file_path).exists(), source_name, expires_in_days))
                return {"id": 99}

            def wait_import_job(self, job_id, timeout=None):
                calls.append(("wait", job_id, timeout))
                return {"id": 99, "status": "completed"}

            def close(self):
                calls.append(("close",))

        code = self._run(FakeUploader())
        self.assertEqual(code, 0)
        # 上传、轮询、关闭 都被调用（构造由 mock 替换，不验证 api_key）
        upload = [c for c in calls if c[0] == "upload"]
        self.assertEqual(len(upload), 1)
        self.assertTrue(upload[0][1])  # 上传的文件确实存在
        self.assertEqual(upload[0][3], 7)  # 默认 7 天有效期
        self.assertIn(("wait", 99, 30.0), calls)
        self.assertIn(("close",), calls)

    def test_upload_failure_does_not_fail_registration(self) -> None:
        class BoomUploader:
            def __init__(self, **kw):
                pass

            def upload_proxy_file(self, **kw):
                raise RuntimeError("上传接口 500")

            def wait_import_job(self, **kw):
                raise AssertionError("不应轮询")

            def close(self):
                pass

        code = self._run(BoomUploader())
        # 注册成功，上传失败不影响 exit code
        self.assertEqual(code, 0)
        entries = {e["email"]: e for e in self._read_pool()}
        self.assertEqual(entries["a@outlook.com"]["status"], "used")


if __name__ == "__main__":
    unittest.main()
