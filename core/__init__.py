"""core 层：底层 HTTP 与请求构建，不依赖上层模块。"""

from core.client import ApiClient
from core.headers import build_browser_headers
from core.multipart import encode_multipart
from core.proxy_pool import (
    ProxyPool,
    ProxyPoolError,
    ProxyPoolExpiredError,
    ProxyPoolFileError,
    ProxyPoolUnavailableError,
)

__all__ = [
    "ApiClient",
    "ProxyPool",
    "ProxyPoolError",
    "ProxyPoolExpiredError",
    "ProxyPoolFileError",
    "ProxyPoolUnavailableError",
    "build_browser_headers",
    "encode_multipart",
]
