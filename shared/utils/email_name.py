"""项目级邮箱名生成：英文名 + 3-4 位数字，域名从可用列表随机选取。

各注册任务（ProxyScrape / Bitdeer / Grok）新建 Cloud Mail 时共用本模块，
避免各 app 各自维护一份名字库和「只取第一个域名」的旧逻辑。

名字来自 ``faker`` 的 en_US 人名库（690 个名 / 1000 个姓），取代原先手写的
48 个名字——后者在批量注册时 local part 重复率过高。
"""

from __future__ import annotations

import random
import re
import threading

from faker import Faker

# Faker 实例非线程安全，而多个注册任务会并发调用，因此统一加锁。
_faker = Faker("en_US")
_faker_lock = threading.Lock()

_LOCAL_PART_MAX = 20  # 部分邮箱服务对 local part 有长度限制，留出余量


def _clean(name: str) -> str:
    """去掉重音、连字符、撇号等，只留小写字母（O'Brien -> obrien）。"""
    return re.sub(r"[^a-z]", "", name.lower())


def generate_email_local_part() -> str:
    """随机英文名 + 3-4 位数字，如 ``owen547``、``owenmartin3812``。

    返回值保证匹配 ``^[a-z]+[0-9]{3,4}$``，与旧实现的格式契约一致。
    """
    with _faker_lock:
        first = _clean(_faker.first_name())
        last = _clean(_faker.last_name())

    # 三种形态混用，比单一「名+数字」更接近真实邮箱，也进一步降低碰撞率
    style = random.randint(0, 2)
    if style == 0:
        stem = first
    elif style == 1:
        stem = first + last
    else:
        stem = first[:1] + last

    stem = stem[:_LOCAL_PART_MAX] or "user"
    digits = random.randint(3, 4)
    suffix = "".join(str(random.randint(0, 9)) for _ in range(digits))
    return f"{stem}{suffix}"


def pick_email_domain(available_domains: list[str]) -> str:
    """从全部可用域名中随机选一个（去空白后忽略空项）。"""
    domains = [str(d).strip() for d in available_domains if str(d).strip()]
    if not domains:
        raise RuntimeError("Cloud Mail 可用域名未配置")
    return random.choice(domains)


def create_cloud_email(*, cloud_provider, available_domains: list[str], logger, attempts: int = 3) -> str:
    """通过 Cloud Mail 为本轮注册创建一个新邮箱。

    local part 为英文名 + 3-4 位数字；域名从 ``available_domains`` 全量随机选取，
    失败最多重试 ``attempts`` 次。
    """
    if cloud_provider is None:
        raise RuntimeError("Cloud Mail 可用域名未配置")
    pick_email_domain(available_domains)  # 提前校验空列表
    for attempt in range(1, attempts + 1):
        try:
            account = cloud_provider.create_account(
                generate_email_local_part(), pick_email_domain(available_domains)
            )
            logger.info("Cloud Mail 已新建本轮邮箱: %s", account.email)
            return account.email
        except Exception as exc:
            logger.warning("Cloud Mail 新建邮箱失败（第 %d/%d 次）: %s", attempt, attempts, exc)
    raise RuntimeError(f"Cloud Mail 连续新建邮箱失败（已重试 {attempts} 次）")


__all__ = ["create_cloud_email", "generate_email_local_part", "pick_email_domain"]
