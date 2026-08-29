"""跨浏览器后端的拟人化输入模块。

浏览器自动化里最容易暴露的不是指纹而是**操作节奏**：`fill()` / `insertText`
一次性写入整段文本，没有 keydown/keyup 序列；`click()` 直接命中元素正中心，
鼠标没有移动轨迹。这两点都是风控的强特征。

本模块把「怎么动」（算法）和「用什么 API 动」（后端）拆开：

- 算法层是纯函数，不依赖任何浏览器库，参数写死在模块常量里；
- 后端适配器把算法产出的动作翻译成 Playwright 或 DrissionPage/CDP 调用；
- `HumanInput` 是各应用唯一需要接触的门面。

新接入的项目只要挑一个后端实例化 `HumanInput` 即可复用同一套节奏。
"""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Protocol

__all__ = [
    "HumanInput",
    "InputBackend",
    "PlaywrightBackend",
    "DrissionBackend",
    "bezier_points",
    "click_offset",
    "key_delay",
    "should_typo",
    "thinking_pause",
    "typo_char",
]

# 拟人化节奏参数：刻意写死，不开放为配置项。这些值是在真实站点上调出来的，
# 暴露成配置只会让不同应用漂移出各自的方言，失去「统一一套」的意义。
TYPO_PROBABILITY = 0.04
KEY_DELAY_MEAN = 0.09
KEY_DELAY_STD = 0.04
KEY_DELAY_MIN = 0.03
KEY_DELAY_MAX = 0.4
TYPE_ROUNDS = 2
DEFAULT_MOUSE_ORIGIN = (640, 450)


# --------------------------------------------------------------------------
# 算法层（纯函数，无浏览器依赖）
# --------------------------------------------------------------------------

def key_delay() -> float:
    """键间延迟。正态分布比均匀分布更接近真实打字节奏。"""
    return min(
        KEY_DELAY_MAX,
        max(KEY_DELAY_MIN, random.gauss(KEY_DELAY_MEAN, KEY_DELAY_STD)),
    )


def thinking_pause(low: float = 0.3, high: float = 1.2) -> None:
    """操作之间的「思考停顿」。"""
    time.sleep(random.uniform(low, high))


def should_typo(ch: str) -> bool:
    """是否对该字符触发「打错重输」。只对小写字母数字生效，避免特殊字符引发意外按键。"""
    return ch.isalnum() and ch.islower() and random.random() < TYPO_PROBABILITY


def typo_char(ch: str) -> str | None:
    """取一个相邻的错字；输入或结果不是字母数字则返回 None，表示放弃这次错字。"""
    if not ch.isalnum():
        return None
    wrong = chr(ord(ch) + random.choice((-1, 1)))
    return wrong if wrong.isalnum() else None


def click_offset(box: dict) -> tuple[float, float]:
    """元素内的点击落点，落在 30%~70% 区间而非正中心。"""
    return (
        float(box["x"]) + float(box["width"]) * random.uniform(0.3, 0.7),
        float(box["y"]) + float(box["height"]) * random.uniform(0.3, 0.7),
    )


def bezier_points(
    sx: float, sy: float, tx: float, ty: float
) -> list[tuple[float, float, float]]:
    """生成从起点到终点的鼠标轨迹，返回 `(x, y, 该点后的停顿秒数)` 列表。

    三次贝塞尔 + 随机控制点 + ease-in-out 时间重映射 + 每采样点微抖动。
    步间延迟随速度变化：中间快、两端慢。
    """
    dist = ((tx - sx) ** 2 + (ty - sy) ** 2) ** 0.5
    steps = max(8, min(40, int(dist / 18)))
    mx, my = (sx + tx) / 2, (sy + ty) / 2
    nx, ny = -(ty - sy), (tx - sx)  # 与连线垂直的方向
    norm = (nx * nx + ny * ny) ** 0.5 or 1.0
    bend = min(120.0, dist * random.uniform(0.1, 0.3))
    c1x = sx + (tx - sx) / 3 + nx / norm * bend * random.uniform(-1, 1)
    c1y = sy + (ty - sy) / 3 + ny / norm * bend * random.uniform(-1, 1)
    c2x = mx + (tx - mx) / 2 + nx / norm * bend * random.uniform(-1, 1)
    c2y = my + (ty - my) / 2 + ny / norm * bend * random.uniform(-1, 1)

    points: list[tuple[float, float, float]] = []
    for i in range(1, steps + 1):
        t = i / steps
        u = 1 - t
        te = t * t * (3 - 2 * t)  # ease-in-out：先加速后减速
        x = (
            u * u * u * sx + 3 * u * u * te * c1x
            + 3 * u * te * te * c2x + te * te * te * tx
        )
        y = (
            u * u * u * sy + 3 * u * u * te * c1y
            + 3 * u * te * te * c2y + te * te * te * ty
        )
        x += random.uniform(-1.5, 1.5)
        y += random.uniform(-1.5, 1.5)
        speed = 4 * t * (1 - t)  # 0..1
        points.append((x, y, max(0.004, 0.024 * (1 - speed * 0.6))))
    return points


# --------------------------------------------------------------------------
# 后端适配器
# --------------------------------------------------------------------------

class InputBackend(Protocol):
    """把拟人化动作翻译成具体浏览器库调用。

    `target` 的类型由后端自己定义：Playwright 侧是 Locator / ElementHandle，
    DrissionPage 侧是元素对象。算法层不关心。
    """

    # 后端的 move_mouse 是否自带人类化轨迹。为真时算法层不再叠贝塞尔采样。
    humanizes_movement: bool

    def bounding_box(self, target: Any) -> dict | None: ...
    def move_mouse(self, x: float, y: float) -> None: ...
    def mouse_down(self, x: float, y: float) -> None: ...
    def mouse_up(self, x: float, y: float) -> None: ...
    def send_char(self, ch: str) -> None: ...
    def send_backspace(self) -> None: ...
    def select_all(self) -> None: ...
    def read_value(self, target: Any) -> str: ...
    def append_char(self, target: Any, ch: str) -> None: ...
    def set_value(self, target: Any, text: str) -> None: ...
    def clear(self, target: Any) -> None: ...
    def native_click(self, target: Any) -> None: ...


class PlaywrightBackend:
    """Playwright（含 Camoufox/Firefox）后端。

    本项目的 Playwright 通道一律由 Camoufox 驱动且开着 ``humanize``，它已经
    把每一次 ``mouse.move`` 各自展开成一条人类化轨迹，所以这里声明自带轨迹。
    """

    humanizes_movement = True

    def __init__(self, page: Any) -> None:
        self.page = page

    def bounding_box(self, target: Any) -> dict | None:
        try:
            return target.bounding_box()
        except Exception:
            return None

    def move_mouse(self, x: float, y: float) -> None:
        self.page.mouse.move(x, y)

    def mouse_down(self, x: float, y: float) -> None:
        self.page.mouse.move(x, y)
        self.page.mouse.down()

    def mouse_up(self, x: float, y: float) -> None:
        self.page.mouse.up()

    def send_char(self, ch: str) -> None:
        self.page.keyboard.type(ch)

    def send_backspace(self) -> None:
        self.page.keyboard.press("Backspace")

    def select_all(self) -> None:
        self.page.keyboard.press("Control+A")

    def read_value(self, target: Any) -> str:
        try:
            return str(target.input_value() or "")
        except Exception:
            return ""

    def append_char(self, target: Any, ch: str) -> None:
        target.type(ch)

    def set_value(self, target: Any, text: str) -> None:
        target.fill(text)

    def clear(self, target: Any) -> None:
        target.fill("")

    def native_click(self, target: Any) -> None:
        target.click()


class DrissionBackend:
    """DrissionPage + Chrome CDP 后端。

    CDP 的 ``Input.dispatchMouseEvent`` 是原始事件，没有任何内置轨迹，
    人类化完全靠算法层的贝塞尔采样。
    """

    humanizes_movement = False

    _RECT_JS = (
        "return {x: this.getBoundingClientRect().x,"
        "y: this.getBoundingClientRect().y,"
        "w: this.getBoundingClientRect().width,"
        "h: this.getBoundingClientRect().height};"
    )

    def __init__(self, page: Any) -> None:
        self.page = page
        try:
            from DrissionPage._functions.keys import send_key
        except ImportError:
            send_key = None
        self._send_key = send_key

    def bounding_box(self, target: Any) -> dict | None:
        try:
            rect = target.run_js(self._RECT_JS) or {}
        except Exception:
            return None
        if not rect.get("w"):
            return None
        return {
            "x": float(rect["x"]),
            "y": float(rect["y"]),
            "width": float(rect["w"]),
            "height": float(rect["h"]),
        }

    def move_mouse(self, x: float, y: float) -> None:
        self.page.run_cdp(
            "Input.dispatchMouseEvent", type="mouseMoved", x=int(x), y=int(y)
        )

    def mouse_down(self, x: float, y: float) -> None:
        self.page.run_cdp(
            "Input.dispatchMouseEvent",
            type="mousePressed",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )

    def mouse_up(self, x: float, y: float) -> None:
        self.page.run_cdp(
            "Input.dispatchMouseEvent",
            type="mouseReleased",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )

    def send_char(self, ch: str) -> None:
        if self._send_key is None:
            raise RuntimeError("当前 DrissionPage 版本不支持 send_key")
        if ch.isupper():
            # 大写字母需带 Shift 修饰符（8），否则只会输出小写或丢失
            self._send_key(self.page, 8, ch.lower())
        else:
            self._send_key(self.page, 0, ch)

    def send_backspace(self) -> None:
        # 不能用 DrissionPage 的 send_key(..., "BACKSPACE")：它不在该库的按键表里，
        # 会走 insertText 分支把字面文本 "BACKSPACE" 插进输入框。
        base = dict(
            key="Backspace",
            code="Backspace",
            windowsVirtualKeyCode=8,
            nativeVirtualKeyCode=8,
            text="\\b",
        )
        self.page.run_cdp("Input.dispatchKeyEvent", type="keyDown", **base)
        self.page.run_cdp("Input.dispatchKeyEvent", type="keyUp", **base)

    def select_all(self) -> None:
        base = dict(
            key="a",
            code="KeyA",
            windowsVirtualKeyCode=65,
            nativeVirtualKeyCode=65,
            modifiers=2,  # Ctrl
        )
        self.page.run_cdp("Input.dispatchKeyEvent", type="keyDown", **base)
        self.page.run_cdp("Input.dispatchKeyEvent", type="keyUp", **base)

    def read_value(self, target: Any) -> str:
        try:
            return str(target.run_js("return this.value;") or "")
        except Exception:
            return ""

    def append_char(self, target: Any, ch: str) -> None:
        target.input(ch)

    def set_value(self, target: Any, text: str) -> None:
        target.input(text, clear=True)

    def clear(self, target: Any) -> None:
        target.clear()

    def native_click(self, target: Any) -> None:
        target.click()


# --------------------------------------------------------------------------
# 门面
# --------------------------------------------------------------------------

class HumanInput:
    """拟人化点击与输入。各应用只跟这个类打交道。"""

    def __init__(
        self,
        backend: InputBackend,
        *,
        logger: logging.Logger | None = None,
        origin: tuple[int, int] = DEFAULT_MOUSE_ORIGIN,
    ) -> None:
        self.backend = backend
        self.logger = logger or logging.getLogger(__name__)
        self._last_mouse = origin

    def reset_mouse(self, origin: tuple[int, int] = DEFAULT_MOUSE_ORIGIN) -> None:
        """页面重新加载后重置虚拟鼠标位置。"""
        self._last_mouse = origin

    def pause(self, low: float = 0.3, high: float = 1.2) -> None:
        thinking_pause(low, high)

    def move_to(self, tx: float, ty: float) -> None:
        if getattr(self.backend, "humanizes_movement", False):
            # 后端自带轨迹时再叠一层贝塞尔，会把一次移动放大成几十条子轨迹：
            # Camoufox humanize=0.4 下实测单次点击要 15 秒，足以拖死验证码时效。
            self.backend.move_mouse(tx, ty)
        else:
            for x, y, delay in bezier_points(
                self._last_mouse[0], self._last_mouse[1], tx, ty
            ):
                self.backend.move_mouse(x, y)
                time.sleep(delay)
        self._last_mouse = (int(tx), int(ty))

    def click_point(self, x: float, y: float) -> bool:
        """按视口坐标点击：轨迹移动 -> 反应停顿 -> 按下/抬起分离。"""
        try:
            self.move_to(x, y)
            time.sleep(random.uniform(0.12, 0.4))
            self.backend.mouse_down(x, y)
            time.sleep(random.uniform(0.04, 0.12))
            self.backend.mouse_up(x, y)
            return True
        except Exception as exc:
            self.logger.debug("坐标点击失败 (%s, %s): %s", x, y, exc)
            return False

    def click(self, target: Any) -> None:
        """点击元素。取不到位置或 CDP/Playwright 事件失败时退回原生 click。"""
        box = self.backend.bounding_box(target)
        if not box or not box.get("width"):
            self.backend.native_click(target)
            return
        tx, ty = click_offset(box)
        if not self.click_point(tx, ty):
            self.backend.native_click(target)

    def type_text(self, target: Any, text: str, *, verify: bool = True) -> None:
        """拟人化输入：点击聚焦后逐字符发送真实键盘事件。

        字符事件偶尔会因焦点未落在目标框而丢失，所以输完读值校验，
        不一致就清空重来；两遍都失败降级为直接写入，保证流程不中断。
        """
        text = str(text)
        self.click(target)
        time.sleep(random.uniform(0.2, 0.5))
        for round_no in range(1, TYPE_ROUNDS + 1):
            self._type_once(target, text)
            if not verify or self.backend.read_value(target) == text:
                break
            self.logger.debug("拟人化输入校验不一致（第 %d 遍），清空重试", round_no)
            self._clear(target)
        else:
            self.backend.set_value(target, text)
        time.sleep(random.uniform(0.3, 0.8))

    def type_keys(self, text: str) -> None:
        """向当前焦点逐字符敲键，不绑定元素、不校验。

        用于 OTP 分格输入框：敲完一格焦点会自动跳到下一格，此时校验单个元素的
        值没有意义，清空重来更会把已填的格子打乱。
        """
        for ch in str(text):
            try:
                self.backend.send_char(ch)
            except Exception as exc:
                self.logger.debug("敲键失败 %r: %s", ch, exc)
                return
            time.sleep(key_delay())

    def _type_once(self, target: Any, text: str) -> None:
        for ch in text:
            if should_typo(ch):
                wrong = typo_char(ch)
                if wrong:
                    try:
                        self.backend.send_char(wrong)
                        time.sleep(random.uniform(0.15, 0.45))
                        self.backend.send_backspace()
                        time.sleep(random.uniform(0.1, 0.25))
                    except Exception:
                        pass
            try:
                self.backend.send_char(ch)
            except Exception:
                self.backend.append_char(target, ch)
            time.sleep(key_delay())

    def _clear(self, target: Any) -> None:
        try:
            self.backend.select_all()
            time.sleep(0.05)
            self.backend.send_backspace()
            return
        except Exception:
            pass
        try:
            self.backend.clear(target)
        except Exception:
            pass
