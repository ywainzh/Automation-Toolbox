"""外部依赖抽象接口。

- TurnstileProvider：提供 Cloudflare Turnstile token（注册接口必填）
- VerificationCodeProvider：阻塞等待邮箱验证码

不同的人工作业方式或邮箱服务只需实现对应接口，并在 config 切换
``provider`` 字段；业务编排无需感知具体实现。
"""

from abc import ABC, abstractmethod


class TurnstileProvider(ABC):
    """Turnstile token 提供者。"""

    @abstractmethod
    def get_token(self, *, email: str = "", password: str = "") -> str:
        """返回一个新鲜、未使用过的 Cloudflare Turnstile token。

        token 单次使用且有效期约 5 分钟，须紧邻 register 调用获取。
        浏览器实现可用 ``email`` / ``password`` 预填当前注册表单；不需要
        表单信息的实现可以忽略这两个参数。
        """


class VerificationCodeProvider(ABC):
    """邮箱验证码提供者。"""

    @abstractmethod
    def wait_for_code(self, *, email: str, timeout: float = 120.0) -> str:
        """阻塞等待指定邮箱收到验证码并返回。

        :param email:   注册使用的邮箱（邮箱服务据此筛选邮件）
        :param timeout: 最大等待秒数，超时抛 TimeoutError
        """
