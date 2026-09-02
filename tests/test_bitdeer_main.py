from __future__ import annotations

import threading
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from apps.bitdeer.main import (
    _create_cloud_email,
    _effective_registration_concurrency,
    _run_jobs,
    _run_one_registration,
    _save_account,
    _validate_solver_runtime,
    _validate_run_options,
)


class MainConcurrencyTests(unittest.TestCase):
    def test_cloud_mail_creates_a_new_account_for_each_registration(self) -> None:
        created = []

        class Provider:
            def create_account(self, local_part, domain):
                email = f"{local_part}@{domain}"
                created.append(email)
                return SimpleNamespace(email=email)

        provider = Provider()
        logger = SimpleNamespace(info=lambda *_args: None, warning=lambda *_args: None)
        first = _create_cloud_email(
            cloud_provider=provider,
            available_domains=["mail.test"],
            logger=logger,
        )
        second = _create_cloud_email(
            cloud_provider=provider,
            available_domains=["mail.test"],
            logger=logger,
        )
        self.assertEqual(created, [first, second])
        self.assertEqual(len(created), 2)

    def test_solver_runtime_rejects_missing_ddddocr(self) -> None:
        with patch("apps.bitdeer.main.importlib.util.find_spec", return_value=None):
            with self.assertRaisesRegex(ValueError, "ddddocr"):
                _validate_solver_runtime({"llm": {
                    "api_base": "https://llm.test",
                    "api_key": "secret",
                    "model": "model",
                }})

    def test_solver_runtime_requires_console_llm_settings(self) -> None:
        with patch("apps.bitdeer.main.importlib.util.find_spec", return_value=object()), \
                patch.dict("os.environ", {"LLM_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "API Key.*模型"):
                _validate_solver_runtime({"llm": {"api_base": "https://llm.test"}})

    def test_shared_egress_is_serial_unless_explicitly_allowed(self) -> None:
        self.assertEqual(_effective_registration_concurrency(4), 1)
        self.assertEqual(
            _effective_registration_concurrency(4, fixed_proxy="http://proxy:1"), 1
        )
        self.assertEqual(
            _effective_registration_concurrency(4, allow_shared_egress=True), 4
        )

    def test_proxy_count_limits_registration_concurrency(self) -> None:
        pool = SimpleNamespace(available_count=2)
        self.assertEqual(
            _effective_registration_concurrency(5, proxy_pool=pool), 2
        )

    def test_session_gateway_keeps_requested_concurrency(self) -> None:
        gateway = "http://Default.{session}:pw@gw.test:2260"
        self.assertEqual(
            _effective_registration_concurrency(4, fixed_proxy=gateway), 4
        )

    def test_proxy_pool_still_wins_over_session_gateway(self) -> None:
        pool = SimpleNamespace(available_count=2)
        self.assertEqual(
            _effective_registration_concurrency(
                5, proxy_pool=pool,
                fixed_proxy="http://Default.{session}:pw@gw.test:2260",
            ),
            2,
        )

    def test_validate_run_options(self) -> None:
        self.assertEqual(_validate_run_options(5, 3), (5, 3))
        self.assertEqual(_validate_run_options(2, 5), (2, 2))
        with self.assertRaises(ValueError):
            _validate_run_options(0, 1)
        with self.assertRaises(ValueError):
            _validate_run_options(1, 0)

    def test_run_jobs_respects_max_concurrency(self) -> None:
        lock = threading.Lock()
        active = 0
        peak = 0

        def worker(_index: int) -> bool:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return True

        self.assertEqual(_run_jobs(6, 2, worker), [True] * 6)
        self.assertLessEqual(peak, 2)
        self.assertGreaterEqual(peak, 2)

    def test_run_jobs_isolates_worker_failure(self) -> None:
        def worker(index: int) -> bool:
            if index == 2:
                raise RuntimeError("expected test failure")
            return True

        self.assertEqual(_run_jobs(3, 3, worker), [True, False, True])

    def test_each_registration_worker_builds_and_closes_own_components(self) -> None:
        built = []

        class FakeClient:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class FakeMail:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class FakeProvider:
            def __init__(self) -> None:
                self.http_client = FakeMail()

            def create_account(self, local_part: str, domain: str):
                return SimpleNamespace(email=f"{local_part}@{domain}")

        class FakeFlow:
            def run(self, *, email: str, password: str):
                return SimpleNamespace(
                    email=email,
                    password=password,
                    api_key="",
                    to_dict=lambda: {"email": email, "password": password},
                )

        def build(_config_path, _cfg):
            provider, client = FakeProvider(), FakeClient()
            built.append((provider, client))
            return FakeFlow(), provider, client

        args = SimpleNamespace(password="pw")
        with patch("apps.bitdeer.main._build_components", side_effect=build), \
                patch("apps.bitdeer.main._save_account"), patch("apps.bitdeer.main._import_to_sub2api"):
            results = _run_jobs(
                3,
                3,
                lambda index: _run_one_registration(
                    index,
                    args=args,
                    config_path="config.yaml",
                    cfg={},
                    available_domains=["mail.test"],
                ),
            )
        self.assertEqual(results, [True, True, True])
        self.assertEqual(len(built), 3)
        self.assertTrue(all(client.closed and provider.http_client.closed for provider, client in built))

    def test_save_account_lines_are_not_interleaved(self) -> None:
        account = SimpleNamespace(
            email="test@example.com",
            password="password",
            api_key="key",
            to_dict=lambda: {"email": "test@example.com", "password": "password", "api_key": "key"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            threads = [threading.Thread(target=_save_account, args=(account, tmp)) for _ in range(20)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            out = Path(tmp) / time.strftime("%m%d")
            jsonl = (out / "accounts.jsonl").read_text(encoding="utf-8").splitlines()
            txt = (out / "accounts.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(jsonl), 20)
        self.assertEqual(len(txt), 20)
        self.assertTrue(all(line.endswith('"key"}') for line in jsonl))


if __name__ == "__main__":
    unittest.main()
