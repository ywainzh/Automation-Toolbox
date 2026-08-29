"""浏览器交互共享层。"""
from shared.browser.human_input import (
    DrissionBackend,
    HumanInput,
    InputBackend,
    PlaywrightBackend,
)

__all__ = ["HumanInput", "InputBackend", "PlaywrightBackend", "DrissionBackend"]
