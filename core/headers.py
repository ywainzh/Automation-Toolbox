"""浏览器指纹请求头构建。

从 HAR 抓包（Chrome 151 / Windows）中提取的真实请求头模板。
除 referer 外均为常量，供所有业务请求复用。
"""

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
SEC_FETCH_SITE = "same-origin"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# 各端点对应的 referer（来自 HAR）
REFERER_SIGN_UP = "https://dashboard.proxyscrape.com/v2/sign-up"
REFERER_VERIFY = "https://dashboard.proxyscrape.com/v2/verify"


def build_browser_headers(referer: str, *, extra: dict | None = None) -> dict:
    """构造一套浏览器指纹请求头。

    :param referer: 必填，Referer 头，各端点不同（见 REFERER_* 常量）
    :param extra:   可选，额外头或覆盖默认值（例如 content-type 交给
                    curl_cffi 自动设置时，这里无需传）
    """
    headers = {
        "accept": ACCEPT,
        "accept-encoding": ACCEPT_ENCODING,
        "accept-language": ACCEPT_LANGUAGE,
        "origin": ORIGIN,
        "referer": referer,
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": SEC_CH_UA_MOBILE,
        "sec-ch-ua-platform": SEC_CH_UA_PLATFORM,
        "sec-fetch-dest": SEC_FETCH_DEST,
        "sec-fetch-mode": SEC_FETCH_MODE,
        "sec-fetch-site": SEC_FETCH_SITE,
        "user-agent": USER_AGENT,
    }
    if extra:
        headers.update(extra)
    return headers
