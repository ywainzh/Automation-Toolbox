"""注册资料生成：姓名、密码。

姓名池沿用参考项目（grok-register-panel）的取值范围，密码按配置的最小长度与
特殊字符开关生成，保证同时含大小写、数字、特殊字符，满足 xAI 的密码强度校验。
邮箱 local part 与其他注册任务共用 ``shared.utils.email_name``。
"""

from __future__ import annotations

import random
import secrets
import string

from shared.utils.email_name import generate_email_local_part

_GIVEN_NAMES = (
    "Neo", "Ethan", "Liam", "Noah", "Lucas", "Mason", "Ryan", "Leo",
    "Owen", "Aiden", "Ivan", "Nolan", "Evan", "Kai", "Caleb", "Adam",
    "Ezra", "Miles", "Logan", "Carter", "Hunter", "Jason", "Brian", "Dylan",
    "Alex", "Colin", "Blake", "Gavin", "Henry", "Julian", "Kevin", "Louis",
    "Marcus", "Nathan", "Oscar", "Peter", "Quinn", "Robin", "Simon", "Victor",
)
_FAMILY_NAMES = (
    "Lin", "Wang", "Zhao", "Liu", "Chen", "Zhang", "Xu", "Sun",
    "Guo", "He", "Yang", "Wu", "Zhou", "Tang", "Qin", "Shi",
    "Fang", "Peng", "Cao", "Deng", "Fan", "Fu", "Gao", "Han",
    "Hu", "Jiang", "Kong", "Lu", "Ma", "Nie", "Pan", "Qiao",
    "Ren", "Shao", "Tian", "Xie", "Yan", "Yao", "Yu", "Zeng",
)
_SPECIAL = "!@#$%^&*?"


def build_profile() -> tuple[str, str]:
    """随机生成资料页的名 / 姓。"""
    return random.choice(_GIVEN_NAMES), random.choice(_FAMILY_NAMES)


def generate_password(*, min_length: int = 16, include_special: bool = True) -> str:
    special = _SPECIAL if include_special else ""
    pool = string.ascii_lowercase + string.ascii_uppercase + string.digits + special
    chars = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
    ]
    if special:
        chars.append(secrets.choice(special))
    chars += [secrets.choice(pool) for _ in range(max(int(min_length) - len(chars), 0))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


__all__ = ["build_profile", "generate_email_local_part", "generate_password"]
