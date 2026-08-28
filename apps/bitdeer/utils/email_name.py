"""邮箱名生成器：英文名 + 3-4 位数字。

每次注册实时创建 Cloud Mail 邮箱时用，替代旧的邮箱池（避免脏数据重取）。
名字统一小写；数字位数随机 3 或 4。用 ``random``（非安全场景，速度优先；
密码生成仍用 ``secrets``，见 main._generate_password）。
"""

from __future__ import annotations

import random

# 常见英文名库（小写，无空格，可直接做邮箱 local part）
_FIRST_NAMES = (
    "owen", "sarah", "james", "emma", "liam", "noah", "ava", "mia",
    "lucas", "olivia", "ethan", "isla", "mason", "aria", "logan", "ella",
    "nvidia", "leon", "ruby", "felix", "nora", "ivan", "lily", "max",
    "grace", "hugo", "ivy", "leo", "maya", "nina", "oscar", "paula",
    "quinn", "rose", "samuel", "tina", "una", "victor", "willow", "xena",
    "yara", "zane", "amber", "brian", "chloe", "david", "elsa", "finn",
)


def generate_email_local_part() -> str:
    """随机英文名 + 3-4 位数字，如 ``owen547``、``sarahjackson3812``。

    名字从内置英文名库随机选一个；数字位数随机 3 或 4；拼成 local part。
    """
    name = random.choice(_FIRST_NAMES)
    digits = random.randint(3, 4)
    suffix = "".join(str(random.randint(0, 9)) for _ in range(digits))
    return f"{name}{suffix}"


__all__ = ["generate_email_local_part"]
