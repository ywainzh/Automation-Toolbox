"""API 端点基类：统一依赖注入 ApiClient，约定 referer 传入。"""

from __future__ import annotations

import logging

from shared.core.client import ApiClient
from shared.utils.logger import get_logger


class ApiEndpoint:
    """所有端点类的基类。

    子类通过 ``self.client`` 发请求，并在方法内传入对应页面的 referer
    （见 core.headers.REFERER_* 常量）。
    """

    def __init__(self, client: ApiClient) -> None:
        self.client = client
        self.logger: logging.Logger = get_logger(self.__class__.__name__)
