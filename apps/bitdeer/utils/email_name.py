"""兼容旧导入：邮箱名生成已抽到 ``shared.utils.email_name``。"""

from shared.utils.email_name import generate_email_local_part

__all__ = ["generate_email_local_part"]
