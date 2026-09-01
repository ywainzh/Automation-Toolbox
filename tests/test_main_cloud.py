from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import apps.proxyscrape.main as main_mod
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


def _result(email: str):
    return MagicMock(
        registration=_registration(email),
        overview=MagicMock(key="k", is_trial=True, max_connections=5, bandwidth=100),
        account_id=f"acc-{email.split('@')[0]}",
        proxies=[],
        accounts_summary=[],
    )


class FakeSession:
    def request(self, **kwargs):
        raise AssertionError("不应真正发出网络请求")

    def close(self):
        pass


class FakeCloudProvider:
    """可编程 Cloud 提供者：拉列表 + 新建邮箱。"""

    def __init__(self, accounts=None):
        from shared.models.mail import EmailAccount

        self.accounts = accounts or []
        self.created: list[str] = []
        self.fail_create = False

    def fetch_accounts(self):
        return list(self.accounts)

    def create_account(self, local_part, domain):
        if self.fail_create:
            raise RuntimeError("Cloud 新建失败")
        from shared.models.mail import EmailAccount

        email = f"{local_part}@{domain}"
        self.created.append(email)
        return EmailAccount(email=email, row_type="primary", primary_account=email, aliases=[])


def _make_cfg(root: Path, pool_file: Path, *, provider="microsoft") -> Path:
    """写一份含 cloud_mail 段的 config，返回配置路径。"""
    cfg_path = root / "config.yaml"
    cfg_path.write_text(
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
  provider: {provider}
  manual_code: ""
  poll_interval: 5
  timeout: 180
  microsoft:
    base_url: https://mail.example.test
    api_key: "test-key"
    pool_file: {pool_file}
    fetch_on_start: false
    min_unused: 20
    max_failures: 2
    force_refresh: false
  cloud_mail:
    api_base_url: http://yahooooo.cc.cd
    admin_email: admin@yahooooo.cc.cd
    admin_password: admin123
    available_domains: ["0222999.xyz", "zyspeed.xyz"]
    pool_file: {pool_file}
    fetch_on_start: false
    min_unused: 20
    max_failures: 2
    force_refresh: false
flow:
  reset_code_if_needed: false
output:
  dir: ""
""",
        encoding="utf-8",
    )
    return cfg_path


def _write_pool(pool_file: Path, emails: list[dict]) -> None:
    pool_file.write_text(
        json.dumps({"version": 1, "emails": emails}, ensure_ascii=False),
        encoding="utf-8",
    )


def _entry(email: str, status="unused", source="microsoft") -> dict:
    return {
        "email": email,
        "primary": email,
        "source": source,
        "status": status,
        "failure_count": 0,
        "created_at": "2026-08-15T00:00:00Z",
        "used_at": None,
        "last_error": "",
    }


class AcquireEmailTests(unittest.TestCase):
    """直接测试 main._acquire_email 的多源取用与新建逻辑。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pool_file = self.root / "email_pool.json"
        self.cfg = _make_cfg(self.root, self.pool_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_pool(self):
        from apps.proxyscrape.core.email_pool import EmailPool

        pool = EmailPool(self.pool_file, max_failures=2)
        return pool

    def _acquire(self, pool, providers):
        return main_mod._acquire_email(
            main_mod._load_config(str(self.cfg)), pool, providers,
            config_path=str(self.cfg), prefix="dylan",
            logger=MagicMock(spec=["info", "warning", "debug", "error"]),
        )

    def test_new_runtime_path_creates_cloud_email_every_time(self):
        cloud = FakeCloudProvider([])
        cfg = main_mod._load_config(str(self.cfg))
        logger = MagicMock(spec=["info", "warning"])

        domains = list(main_mod._build_cloud_domains(cfg))

        first = main_mod._create_cloud_email(
            cloud_provider=cloud, available_domains=domains, logger=logger
        )
        second = main_mod._create_cloud_email(
            cloud_provider=cloud, available_domains=domains, logger=logger
        )

        self.assertEqual(cloud.created, [first, second])
        self.assertEqual(len(cloud.created), 2)

    def test_microsoft_preferred_then_cloud_new(self):
        """count=1：微软池空，Cloud 列表有邮箱 -> 用 Cloud；用完新建。"""
        # 预置 1 个 cloud 邮箱
        _write_pool(self.pool_file, [_entry("c1@0222999.xyz", source="cloud_mail")])
        pool = self._make_pool()
        cloud = FakeCloudProvider()
        providers = {"microsoft": FakeCloudProvider([]), "cloud": cloud}

        email = self._acquire(pool, providers)
        self.assertEqual(email, "c1@0222999.xyz")

        # 再取一次 -> 池空 -> 新建
        pool.mark_used(email)
        pool.save()
        email2 = self._acquire(pool, providers)
        self.assertTrue(email2.endswith("@0222999.xyz"))
        self.assertTrue(cloud.created, "应该有 Cloud 新建记录")

    def test_cloud_create_account_upserts_into_pool(self):
        _write_pool(self.pool_file, [])
        pool = self._make_pool()
        cloud = FakeCloudProvider([])
        providers = {"microsoft": FakeCloudProvider([]), "cloud": cloud}
        email = self._acquire(pool, providers)
        self.assertEqual(cloud.created, [email])
        # 已是 in_progress（被取用）
        self.assertEqual(pool.status(email), "in_progress")

    def test_cloud_create_failure_retries_and_raises(self):
        _write_pool(self.pool_file, [])
        pool = self._make_pool()
        cloud = FakeCloudProvider([])
        cloud.fail_create = True
        providers = {"microsoft": FakeCloudProvider([]), "cloud": cloud}

        # 新建失败重试 3 次后抛 RuntimeError
        with self.assertRaises(RuntimeError):
            self._acquire(pool, providers)
        self.assertEqual(len(cloud.created), 0)

    def test_cloud_list_refresh_on_start_when_empty(self):
        """fetch_on_start + 该 source 无记录 -> 调用 fetch_accounts 填充。"""
        cfg = _make_cfg(self.root, self.pool_file, provider="microsoft")
        from shared.models.mail import EmailAccount

        # 覆写使用 fetch_on_start: true 的配置
        cfg.write_text(cfg.read_text(encoding="utf-8").replace(
            "fetch_on_start: false", "fetch_on_start: true"
        ), encoding="utf-8")
        self.cfg = cfg

        _write_pool(self.pool_file, [])
        pool = self._make_pool()
        cloud = FakeCloudProvider([
            type("A", (), {"email": "f1@0222999.xyz", "primary_account": "f1@0222999.xyz"})()
        ])
        providers = {"microsoft": FakeCloudProvider([]), "cloud": cloud}
        email = self._acquire(pool, providers)
        self.assertEqual(email, "f1@0222999.xyz")
        self.assertEqual(pool.source_of(email), "cloud_mail")

    def test_microsoft_list_failure_falls_back_to_cloud(self):
        """微软列表接口异常时，Cloud Mail 仍可提供列表邮箱。"""
        _write_pool(self.pool_file, [])
        pool = self._make_pool()

        class BrokenMicrosoft:
            def fetch_accounts(self):
                raise RuntimeError("microsoft unavailable")

        cloud = FakeCloudProvider([
            type("A", (), {"email": "fallback@0222999.xyz", "primary_account": "fallback@0222999.xyz"})()
        ])
        providers = {"microsoft": BrokenMicrosoft(), "cloud": cloud}
        cfg = _make_cfg(self.root, self.pool_file, provider="auto")
        self.cfg = cfg

        email = self._acquire(pool, providers)
        self.assertEqual(email, "fallback@0222999.xyz")
        self.assertEqual(pool.source_of(email), "cloud_mail")


class MainAutoIntegrationTests(unittest.TestCase):
    """provider=auto 时 main() 全链路：池取用、注册、标记。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_auto_uses_pool_and_marks_used(self):
        from apps.proxyscrape.api.account import AccountApi
        from apps.proxyscrape.api.auth import AuthApi
        from shared.core.client import ApiClient
        from apps.proxyscrape.core.mail_http import MailHttpClient
        from apps.proxyscrape.services.register_flow import RegisterFlow

        pool_file = self.root / "email_pool.json"
        cfg = _make_cfg(self.root, pool_file, provider="auto")
        _write_pool(pool_file, [_entry("m1@outlook.com", source="microsoft")])

        cloud = FakeCloudProvider([])

        with (
            patch.object(ApiClient, "_build_session", return_value=FakeSession()),
            patch.object(MailHttpClient, "_build_session", return_value=FakeSession()),
            patch.object(RegisterFlow, "run", autospec=True,
                         side_effect=lambda flow_self, *, email, password: _result(email)),
            patch.object(main_mod.time, "sleep", return_value=None),
            patch("apps.proxyscrape.main._build_cloud_provider", return_value=cloud),
            patch("apps.proxyscrape.main._build_microsoft_provider",
                  return_value=FakeCloudProvider([])),
        ):
            code = main_mod.main(
                ["--config", str(cfg), "--turnstile-token", "t"]
            )
        self.assertEqual(code, 0)
        # 邮箱已标记为 used
        entries = json.loads(pool_file.read_text(encoding="utf-8"))["emails"]
        self.assertEqual(entries[0]["status"], "used")


if __name__ == "__main__":
    unittest.main()
