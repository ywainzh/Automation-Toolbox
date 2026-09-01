"""浏览器指纹请求头构建。

从 HAR 抓包（Chrome 151 / Windows）中提取的真实请求头模板。
除 referer / origin 外均为常量，供所有业务请求复用。
"""

from urllib.parse import urlsplit

# 指纹常量（来自 dashboard.proxyscrape.com.har 的 register 请求）
ACCEPT = "application/json, text/plain, */*"
ACCEPT_ENCODING = "gzip, deflate, br, zstd"
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9"
ORIGIN = "https://dashboard.proxyscrape.com"
SEC_CH_UA = '"Not=A?Brand";v="99", "Google Chrome";v="151", "Chromium";v="151"'
SEC_CH_UA_MOBILE = "?0"
SEC_CH_UA_PLATFORM = '"Windows"'
SEC_FETCH_DEST = "empty"
SEC_FETCH_MODE = "cors"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# 各端点对应的 referer（来自 HAR）
REFERER_SIGN_UP = "https://dashboard.proxyscrape.com/v2/sign-up"
REFERER_VERIFY = "https://dashboard.proxyscrape.com/v2/verify"


def _origin_tuple(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) 三元组；端口缺省时补 http=80 / https=443。"""
    parts = urlsplit(str(url or "").strip())
    if not (parts.scheme and parts.hostname):
        return None
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme, 0)
    return parts.scheme, parts.hostname.lower(), port


def _registrable_domain(host: str) -> str:
    """取末两段作为可注册域（a.b.example.com -> example.com）。

    未引入公共后缀表，因此 ``foo.co.uk`` 这类多段后缀会被判为跨站；
    本仓库涉及的站点（bitdeer.com / x.ai / proxyscrape.com）均为两段，不受影响。
    """
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def sec_fetch_site(referer: str, url: str) -> str:
    """按浏览器规则判定 Sec-Fetch-Site。

    account.bitdeer.com -> account-api.bitdeer.com 属 same-site 而非
    same-origin；写死成 same-origin 会与 Origin 头自相矛盾，是明显的机器特征。
    """
    src, dst = _origin_tuple(referer), _origin_tuple(url)
    if src is None or dst is None:
        return "none"
    if src == dst:
        return "same-origin"
    if src[0] == dst[0] and _registrable_domain(src[1]) == _registrable_domain(dst[1]):
        return "same-site"
    return "cross-site"


def origin_from_referer(referer: str) -> str:
    """取 referer 的 scheme://host 作为 Origin；无法解析时回退到默认站点。

    本模块被多个 app 共用，Origin 必须跟随各自站点：例如 bitdeer 的
    ``POST /register`` 若带上 proxyscrape 的 Origin，服务端会直接以
    ``403 Invalid CORS request`` 拒绝。
    """
    parts = urlsplit(str(referer or "").strip())
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ORIGIN


def build_browser_headers(referer: str, url: str, *, extra: dict | None = None) -> dict:
    """构造一套浏览器指纹请求头。

    :param referer: 必填，Referer 头，各端点不同（见 REFERER_* 常量）
    :param url:     必填，本次请求的完整目标 URL，用于判定 Sec-Fetch-Site
    :param extra:   可选，额外头或覆盖默认值（例如 content-type 交给
                    curl_cffi 自动设置时，这里无需传）
    """
    headers = {
        "accept": ACCEPT,
        "accept-encoding": ACCEPT_ENCODING,
        "accept-language": ACCEPT_LANGUAGE,
        "origin": origin_from_referer(referer),
        "referer": referer,
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": SEC_CH_UA_PLATFORM,
        "sec-fetch-dest": SEC_FETCH_DEST,
        "sec-fetch-mode": SEC_FETCH_MODE,
        "sec-fetch-site": sec_fetch_site(referer, url),
        "user-agent": USER_AGENT,
    }
    if extra:
        headers.update(extra)
    return headers
