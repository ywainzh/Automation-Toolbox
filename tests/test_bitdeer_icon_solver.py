from __future__ import annotations

import io
import json
import logging
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from apps.bitdeer.providers.captcha.camoufox_sign_up import (
    BitdeerSignUpBrowser,
    SendCodeError,
    _point_in_rect,
)
from apps.bitdeer.providers.captcha.icon_solver import (
    IconSolveTimeout,
    LlmPermanentError,
    _configured_vl,
    _global_vote_assignment,
    _parse_answers,
    _run_with_llm_slot,
    _third_vote_has_freshness_budget,
    locate_icons,
)


class IconSolverTests(unittest.TestCase):
    def _make_solve_loop_browser(self, debug_root: str):
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.logger = logging.getLogger("test")
        browser.timeout = 10
        browser.solve_timeout = 10
        browser.challenge_freshness_timeout = 10
        browser._captcha_result = {}
        browser._no_widget_seconds = 0.0
        browser._question_number = 0
        browser.debug_root = debug_root
        browser._debug_mode = False
        browser.llm_api_base = "https://llm.test"
        browser.llm_api_key = "secret"
        browser.llm_model = "configured-model"
        browser.llm_semaphore = None
        browser.cv_first = False
        return browser

    def test_solve_loop_refreshes_after_server_reject_then_continues(self):
        data = {
            "bgUrl": "https://captcha.test/bg.png",
            "prompts": ["https://captcha.test/prompt.png"],
            "bg": {"x": 100, "y": 100, "w": 300, "h": 200},
        }

        with tempfile.TemporaryDirectory() as tmp:
            browser = self._make_solve_loop_browser(tmp)
            refreshes = []
            submissions = []

            def submit(_page, _bg, _deadline):
                submissions.append(True)
                if len(submissions) == 1:
                    browser._captcha_result = {
                        "err": "人机验证失败 code=2538 msg=",
                        "code": 2538,
                    }
                else:
                    browser._captcha_result = {"ok": True, "code": 2000}
                return None, 0

            def refresh(_page):
                refreshes.append(True)
                browser._captcha_result = {}

            page = SimpleNamespace(
                evaluate=lambda script: data if script == browser._WIDGET_JS else {},
                mouse=SimpleNamespace(click=lambda *_args: None),
            )
            browser._wait_for_stable_widget_data = lambda _page, _deadline: data
            browser._submit_and_wait = submit
            browser._refresh_captcha = refresh

            with patch(
                "apps.bitdeer.providers.captcha.icon_solver.download_image",
                return_value=b"image",
            ), patch(
                "apps.bitdeer.providers.captcha.icon_solver.locate_icons",
                return_value=[(0.5, 0.5)],
            ), patch(
                "apps.bitdeer.providers.captcha.camoufox_sign_up.time.sleep"
            ):
                browser._solve_loop(page, max_attempts=2)

        self.assertEqual(len(submissions), 2)
        self.assertEqual(len(refreshes), 1)

    def test_solve_loop_stops_after_server_reject_attempt_limit(self):
        data = {
            "bgUrl": "https://captcha.test/bg.png",
            "prompts": ["https://captcha.test/prompt.png"],
            "bg": {"x": 100, "y": 100, "w": 300, "h": 200},
        }

        with tempfile.TemporaryDirectory() as tmp:
            browser = self._make_solve_loop_browser(tmp)
            refreshes = []

            def submit(_page, _bg, _deadline):
                browser._captcha_result = {
                    "err": "人机验证失败 code=2544 msg=",
                    "code": 2544,
                }
                return None, 0

            def refresh(_page):
                refreshes.append(True)
                browser._captcha_result = {}

            page = SimpleNamespace(
                evaluate=lambda script: data if script == browser._WIDGET_JS else {},
                mouse=SimpleNamespace(click=lambda *_args: None),
            )
            browser._wait_for_stable_widget_data = lambda _page, _deadline: data
            browser._submit_and_wait = submit
            browser._refresh_captcha = refresh

            with patch(
                "apps.bitdeer.providers.captcha.icon_solver.download_image",
                return_value=b"image",
            ), patch(
                "apps.bitdeer.providers.captcha.icon_solver.locate_icons",
                return_value=[(0.5, 0.5)],
            ), patch(
                "apps.bitdeer.providers.captcha.camoufox_sign_up.time.sleep"
            ):
                with self.assertRaisesRegex(SendCodeError, "尝试 2 次仍未通过"):
                    browser._solve_loop(page, max_attempts=2)

        self.assertEqual(len(refreshes), 1)

    def test_configured_model_accepts_v1_base_and_retries_429(self):
        success = io.BytesIO(json.dumps({
            "choices": [{"message": {"content": "ok"}}]
        }).encode())
        rate_limited = urllib.error.HTTPError(
            "https://llm.test/v1/chat/completions", 429, "rate limited", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=[rate_limited, success]) as open_url, \
                patch("apps.bitdeer.providers.captcha.icon_solver.time.sleep") as sleep:
            result = _configured_vl(
                b"image", "prompt", api_base="https://llm.test/v1/",
                api_key="secret", model="configured-model", timeout=5,
            )

        self.assertEqual(result, "ok")
        self.assertEqual(open_url.call_count, 2)
        self.assertEqual(
            open_url.call_args_list[0].args[0].full_url,
            "https://llm.test/v1/chat/completions",
        )
        payload = json.loads(open_url.call_args_list[0].args[0].data)
        self.assertEqual(payload["model"], "configured-model")
        sleep.assert_called_once()

    def test_configured_model_does_not_retry_auth_failure(self):
        denied = urllib.error.HTTPError(
            "https://llm.test/v1/chat/completions", 401, "denied", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=denied) as open_url, \
                patch("apps.bitdeer.providers.captcha.icon_solver.time.sleep") as sleep:
            with self.assertRaisesRegex(LlmPermanentError, "HTTP 401"):
                _configured_vl(
                    b"image", "prompt", api_base="https://llm.test",
                    api_key="secret", model="configured-model", timeout=5,
                )
        self.assertEqual(open_url.call_count, 1)
        sleep.assert_not_called()

    def test_all_vote_samples_use_configured_model(self):
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode(".png", image)
        self.assertTrue(ok)
        answers = '[{"row":0,"answer":"A"},{"row":1,"answer":"B"}]'
        fake_ddddocr = SimpleNamespace(DdddOcr=lambda **_kwargs: object())

        with patch.dict(sys.modules, {"ddddocr": fake_ddddocr}), \
                patch("apps.bitdeer.providers.captcha.icon_solver._detect_boxes",
                      return_value=[(0, 0, 40, 40), (50, 50, 90, 90)]), \
                patch("apps.bitdeer.providers.captcha.icon_solver._build_combo",
                      return_value=b"combo"), \
                patch("apps.bitdeer.providers.captcha.icon_solver.random.shuffle",
                      side_effect=lambda values: values.reverse()), \
                patch("apps.bitdeer.providers.captcha.icon_solver._configured_vl",
                      side_effect=[answers, answers, answers]) as configured:
            points = locate_icons(
                bg_bytes=encoded.tobytes(),
                prompt_imgs=[(b"one", "one"), (b"two", "two")],
                llm_api_base="https://llm.test",
                llm_api_key="secret",
                llm_model="configured-model",
                deadline=time.monotonic() + 10,
                freshness_deadline=time.monotonic() + 10,
            )

        self.assertEqual(len(points), 2)
        self.assertEqual(configured.call_count, 3)
        self.assertTrue(all(item.kwargs["model"] == "configured-model"
                            for item in configured.call_args_list))

    def test_parse_strict_json_and_code_fence(self):
        text = "```json\n[{\"row\":0,\"answer\":\"B\"},{\"row\":1,\"answer\":\"A\"}]\n```"
        self.assertEqual(_parse_answers(text, 2), {0: "B", 1: "A"})

    def test_parse_rejects_duplicate_rows_or_letters(self):
        self.assertEqual(
            _parse_answers('[{"row":0,"answer":"A"},{"row":0,"answer":"B"}]', 2), {}
        )
        self.assertEqual(
            _parse_answers('[{"row":0,"answer":"A"},{"row":1,"answer":"A"}]', 2), {}
        )

    def test_global_vote_enforces_unique_assignment(self):
        result = _global_vote_assignment(
            [{0: 0, 1: 1, 2: 2}, {0: 0, 1: 2, 2: 1}, {0: 0, 1: 1, 2: 2}],
            3,
            3,
        )
        self.assertEqual(result, {0: 0, 1: 1, 2: 2})

    def test_global_vote_rejects_tie(self):
        self.assertIsNone(
            _global_vote_assignment([{0: 0, 1: 1}, {0: 1, 1: 0}], 2, 2)
        )

    def test_point_in_rect_has_safe_padding(self):
        rect = {"x": 489, "y": 317, "w": 302, "h": 201}
        self.assertTrue(_point_in_rect(640, 417, rect))
        self.assertFalse(_point_in_rect(489, 417, rect))
        self.assertFalse(_point_in_rect(840, 417, rect))

    def test_widget_script_filters_hidden_instances(self):
        script = BitdeerSignUpBrowser._WIDGET_JS
        self.assertIn("candidateCount", script)
        self.assertIn("s.display !== 'none'", script)
        self.assertIn("r.width >= 50", script)

    def test_widget_stability_allows_subpixel_rect_jitter(self):
        left = ("bg", ("p1", "p2"), (100.0, 200.0, 300.0, 180.0))
        right = ("bg", ("p1", "p2"), (100.4, 199.8, 300.3, 180.1))
        self.assertTrue(BitdeerSignUpBrowser._widget_signatures_match(left, right))

    def test_confirm_script_supports_shadow_dom_and_determine_text(self):
        script = BitdeerSignUpBrowser._CONFIRM_BUTTON_JS
        self.assertIn("shadowRoot", script)
        self.assertIn("确定", script)
        self.assertIn("r.width > 1", script)

    def test_confirm_button_rejects_zero_size_or_zero_coordinate(self):
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.window_width = 1280
        browser.window_height = 900
        browser.logger = logging.getLogger("test")
        bg = {"x": 100, "y": 100, "w": 300, "h": 200}
        page = SimpleNamespace(evaluate=lambda *_args: {"x": 0, "y": 0, "w": 0, "h": 0})
        self.assertIsNone(browser._find_confirm_button(page, bg))

    def test_confirm_submit_retries_only_once(self):
        clicks = []
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.logger = logging.getLogger("test")
        browser._captcha_result = {}
        rect = {"x": 200, "y": 300, "w": 60, "h": 30, "text": "确定"}
        browser._find_confirm_button = lambda _page, _bg: rect
        page = SimpleNamespace(mouse=SimpleNamespace(click=lambda x, y: clicks.append((x, y))))
        found, count = browser._submit_and_wait(
            page, {"x": 100, "y": 100, "w": 300, "h": 200},
            time.monotonic() + 0.08, retry_after=0.01,
        )
        self.assertEqual(found, rect)
        self.assertEqual(count, 2)
        self.assertEqual(len(clicks), 2)

    def test_confirm_wait_pumps_playwright_response_events(self):
        clicks = []
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.logger = logging.getLogger("test")
        browser._captcha_result = {}
        rect = {"x": 200, "y": 300, "w": 60, "h": 30, "text": "确定"}
        browser._find_confirm_button = lambda _page, _bg: rect

        def pump(_milliseconds):
            browser._captcha_result["ok"] = True

        page = SimpleNamespace(
            mouse=SimpleNamespace(click=lambda x, y: clicks.append((x, y))),
            wait_for_timeout=pump,
        )
        _found, count = browser._submit_and_wait(
            page, {"x": 100, "y": 100, "w": 300, "h": 200},
            time.monotonic() + 1, retry_after=0.01,
        )
        self.assertEqual(count, 1)
        self.assertEqual(len(clicks), 1)

    def test_global_llm_semaphore_caps_parallel_calls(self):
        semaphore = threading.BoundedSemaphore(2)
        lock = threading.Lock()
        active = 0
        peak = 0

        def run_one():
            def call(_remaining):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.02)
                with lock:
                    active -= 1
                return True
            return _run_with_llm_slot(semaphore, time.monotonic() + 1, "test", call)

        with ThreadPoolExecutor(max_workers=6) as executor:
            self.assertTrue(all(executor.map(lambda _i: run_one(), range(6))))
        self.assertEqual(peak, 2)

    def test_expired_deadline_does_not_start_llm_call(self):
        called = False

        def call(_remaining):
            nonlocal called
            called = True

        with self.assertRaises(IconSolveTimeout):
            _run_with_llm_slot(None, time.monotonic() - 1, "expired", call)
        self.assertFalse(called)

    def test_third_vote_rejected_when_predicted_finish_is_stale(self):
        # 最新失败题：前两次分别约 26s/11s；若第三次按较慢样本估算，
        # 加上点击提交预留后会越过 70s 新鲜度边界，应直接换题。
        self.assertFalse(
            _third_vote_has_freshness_budget(
                now=38.0,
                freshness_deadline=70.0,
                sample_seconds=[26.0, 11.0],
                submit_reserve=8.0,
            )
        )
        self.assertTrue(
            _third_vote_has_freshness_budget(
                now=24.0,
                freshness_deadline=70.0,
                sample_seconds=[12.0, 12.0],
                submit_reserve=8.0,
            )
        )

    def test_complete_login_does_not_accept_auth_url_before_page_session_probe(self):
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.logger = logging.getLogger("test")
        browser._debug_mode = False
        browser._login_result = {}
        debug_dir = tempfile.TemporaryDirectory()
        self.addCleanup(debug_dir.cleanup)
        browser.debug_root = debug_dir.name

        class Page:
            url = "https://account.bitdeer.com/zh/sign_up"
            pump_count = 0

            def goto(self, *_args, **_kwargs):
                # 地址栏进入 /auth，但旧页面文档尚未被最终重定向替换。
                self.url = "https://www.bitdeer.ai/auth?service_ticket=redacted"
                raise TimeoutError("navigation pending")

            def wait_for_timeout(self, _milliseconds):
                self.pump_count += 1
                self.url = "https://www.bitdeer.ai/zh/model/apikeys"
                browser._login_result = {"ok": True, "status": 200}

        page = Page()
        browser._page = page
        browser._context = SimpleNamespace(
            cookies=lambda: [{
                "name": "SESSION", "value": "redacted",
                "domain": "www.bitdeer.ai", "path": "/",
            }]
        )

        cookies = browser.complete_login(service_ticket="redacted", timeout=1)
        self.assertGreaterEqual(page.pump_count, 1)
        self.assertEqual(cookies[0]["name"], "SESSION")

    def test_complete_login_recovers_when_auth_lands_on_home(self):
        browser = BitdeerSignUpBrowser.__new__(BitdeerSignUpBrowser)
        browser.logger = logging.getLogger("test")
        browser._debug_mode = False
        browser._login_result = {}
        debug_dir = tempfile.TemporaryDirectory()
        self.addCleanup(debug_dir.cleanup)
        browser.debug_root = debug_dir.name

        class Page:
            url = "https://account.bitdeer.com/zh/sign_up"
            visited = []

            def goto(self, url, **_kwargs):
                self.visited.append(url)
                if url.endswith("/zh/model/apikeys"):
                    self.url = url
                    browser._login_result = {"ok": True, "status": 200}
                else:
                    self.url = "https://www.bitdeer.ai/en"

            def wait_for_timeout(self, _milliseconds):
                return None

        page = Page()
        browser._page = page
        browser._context = SimpleNamespace(
            cookies=lambda: [{
                "name": "User-Token-V1", "value": "redacted",
                "domain": ".bitdeer.ai", "path": "/",
            }]
        )

        browser.complete_login(service_ticket="redacted", timeout=1)
        self.assertTrue(
            any(url.endswith("/zh/model/apikeys") for url in page.visited)
        )

    def test_decision_files_are_isolated_by_question_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            q1 = str(Path(tmp) / "task_1" / "question_1")
            q2 = str(Path(tmp) / "task_2" / "question_1")
            BitdeerSignUpBrowser._update_decision(q1, {"task": 1})
            BitdeerSignUpBrowser._update_decision(q2, {"task": 2})
            self.assertIn('"task": 1', (Path(q1) / "decision.json").read_text(encoding="utf-8"))
            self.assertIn('"task": 2', (Path(q2) / "decision.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
