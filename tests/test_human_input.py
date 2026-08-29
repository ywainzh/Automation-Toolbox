"""共享拟人化输入模块的算法层与 `HumanInput` 行为测试。"""
from __future__ import annotations

import random

import pytest

from shared.browser.human_input import (
    KEY_DELAY_MAX,
    KEY_DELAY_MIN,
    TYPE_ROUNDS,
    HumanInput,
    bezier_points,
    click_offset,
    key_delay,
    should_typo,
    typo_char,
)


class FakeBackend:
    """记录所有原语调用的假后端；``value`` 模拟输入框里的真实内容。"""

    def __init__(self, *, accept_chars: bool = True, humanizes_movement: bool = False) -> None:
        self.accept_chars = accept_chars
        self.humanizes_movement = humanizes_movement
        self.value = ""
        self.moves: list[tuple[float, float]] = []
        self.downs: list[tuple[float, float]] = []
        self.ups: list[tuple[float, float]] = []
        self.native_clicks = 0
        self.set_values: list[str] = []
        self.clears = 0
        self.select_alls = 0
        self.backspaces = 0
        self.box: dict | None = {"x": 100.0, "y": 200.0, "width": 180.0, "height": 40.0}

    def bounding_box(self, target):
        return self.box

    def move_mouse(self, x, y):
        self.moves.append((x, y))

    def mouse_down(self, x, y):
        self.downs.append((x, y))

    def mouse_up(self, x, y):
        self.ups.append((x, y))

    def send_char(self, ch):
        if self.accept_chars:
            self.value += ch

    def send_backspace(self):
        self.backspaces += 1
        self.value = self.value[:-1]

    def select_all(self):
        self.select_alls += 1
        self.value = ""

    def read_value(self, target):
        return self.value

    def append_char(self, target, ch):
        self.value += ch

    def set_value(self, target, text):
        self.set_values.append(text)
        self.value = text

    def clear(self, target):
        self.clears += 1
        self.value = ""

    def native_click(self, target):
        self.native_clicks += 1


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("shared.browser.human_input.time.sleep", lambda _s: None)


@pytest.fixture(autouse=True)
def _seeded():
    random.seed(20260828)


# ---- 算法层 ----

def test_key_delay_within_bounds():
    values = [key_delay() for _ in range(500)]
    assert all(KEY_DELAY_MIN <= v <= KEY_DELAY_MAX for v in values)
    assert len(set(values)) > 1, "延迟必须有抖动，固定值等于没有拟人化"


def test_bezier_ends_at_target_and_step_count_scales():
    points = bezier_points(0.0, 0.0, 600.0, 400.0)
    assert 8 <= len(points) <= 40
    x, y, _ = points[-1]
    # 终点带 ±1.5px 抖动，不会精确落在目标上
    assert abs(x - 600.0) <= 2.0 and abs(y - 400.0) <= 2.0
    assert all(delay > 0 for _x, _y, delay in points)
    # 极短距离也要有下限步数，否则退化成瞬移
    assert len(bezier_points(0.0, 0.0, 3.0, 2.0)) >= 8


def test_click_offset_stays_inside_element_but_off_center():
    box = {"x": 100.0, "y": 200.0, "width": 200.0, "height": 50.0}
    offsets = [click_offset(box) for _ in range(200)]
    assert all(160.0 <= x <= 240.0 for x, _y in offsets)
    assert all(215.0 <= y <= 235.0 for _x, y in offsets)
    assert not all(abs(x - 200.0) < 0.01 for x, _y in offsets)


def test_typo_only_targets_lowercase_alnum():
    assert not should_typo("@")
    assert not should_typo("A")
    assert typo_char("@") is None
    assert typo_char("m") in ("l", "n")


# ---- HumanInput ----

def test_type_text_uses_real_keys_and_human_click():
    backend = FakeBackend()
    HumanInput(backend).type_text(object(), "abc@x.io")
    assert backend.value == "abc@x.io"
    assert backend.native_clicks == 0, "有 bounding box 时不该退回原生 click"
    assert backend.set_values == [], "首遍成功不该降级为直接写入"
    assert len(backend.downs) == 1 and len(backend.ups) == 1
    assert len(backend.moves) >= 8, "点击前必须有鼠标轨迹"


def test_type_text_retries_then_falls_back_to_set_value():
    backend = FakeBackend(accept_chars=False)  # 键盘事件全部丢失
    HumanInput(backend).type_text(object(), "hello")
    assert backend.set_values == ["hello"], "两遍都失败后必须降级写入"
    assert backend.value == "hello"
    assert backend.select_alls == TYPE_ROUNDS, "每遍失败都要先清空再重试"


def test_type_text_skips_verification_when_disabled():
    backend = FakeBackend(accept_chars=False)
    HumanInput(backend).type_text(object(), "hello", verify=False)
    assert backend.set_values == []
    assert backend.select_alls == 0


def test_type_keys_does_not_bind_to_target():
    backend = FakeBackend()
    HumanInput(backend).type_keys("482913")
    assert backend.value == "482913"
    assert backend.downs == [] and backend.native_clicks == 0


def test_click_falls_back_to_native_when_box_missing():
    backend = FakeBackend()
    backend.box = None
    HumanInput(backend).click(object())
    assert backend.native_clicks == 1
    assert backend.downs == []


def test_click_point_reports_failure_instead_of_raising():
    class Broken(FakeBackend):
        def mouse_down(self, x, y):
            raise RuntimeError("CDP 挂了")

    backend = Broken()
    assert HumanInput(backend).click_point(10.0, 20.0) is False


def test_click_retreats_to_native_when_events_fail():
    class Broken(FakeBackend):
        def mouse_down(self, x, y):
            raise RuntimeError("CDP 挂了")

    backend = Broken()
    HumanInput(backend).click(object())
    assert backend.native_clicks == 1


def test_mouse_position_carries_over_between_clicks():
    backend = FakeBackend()
    human = HumanInput(backend, origin=(0, 0))
    human.click_point(500.0, 300.0)
    first_leg = len(backend.moves)
    human.click_point(505.0, 302.0)
    # 第二次几乎没移动，轨迹点数应明显少于第一次的长距离移动
    assert len(backend.moves) - first_leg < first_leg


def test_reset_mouse_restores_origin():
    backend = FakeBackend()
    human = HumanInput(backend, origin=(0, 0))
    human.click_point(800.0, 600.0)
    human.reset_mouse((0, 0))
    before = len(backend.moves)
    human.click_point(800.0, 600.0)
    assert len(backend.moves) - before >= 8


def test_self_humanizing_backend_gets_one_move_not_a_bezier_path():
    """Camoufox 会把每次 mouse.move 各自展开成一条人类化轨迹。

    再叠一层贝塞尔采样等于把一次点击放大成几十条子轨迹，实测 15 秒，
    足以拖死验证码时效，所以自带轨迹的后端只能收到一次移动。
    """
    backend = FakeBackend(humanizes_movement=True)
    human = HumanInput(backend, origin=(0, 0))
    human.click_point(800.0, 600.0)
    assert backend.moves == [(800.0, 600.0)]
    assert human._last_mouse == (800, 600)
