"""Bitdeer 账号 API（account-api.bitdeer.com）。

流程（对照抓包）：
1. 浏览器阶段（providers.captcha）完成图标点选并让前端自己发出
   ``POST /geeTest/geeTestForm`` 与 ``POST /captcha``，验证码凭证在
   请求头中传递，无需脚本介入；
2. 本模块只负责最后一步 ``POST /register``：
   - password 使用页面 JS 同款 RSA（JSEncrypt / PKCS#1 v1.5）公钥加密；
   - 请求头带 language/source/origin/referer，指纹由 curl_cffi 提供。
"""

from __future__ import annotations

import base64
import json
import logging

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from shared.core.client import ApiClient

# sign_up 页面 umi.js 内嵌的 RSA 公钥（2048 位）
RSA_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwCfIVV2MO7qsnmv++1NW
ZdqAbuH9L3J7kw4mb3x/W9DKwRg4k3ZVD0qfVmuElYrhXHIkUQ3fCiHLpOv2+MM0
Wizcqb9qiXv2CBO6NEZR2oFAQTQVIQH2AWXv2pGQp7GHkYgWDEkaGD2Xk2zvqJuB
F0KGs4R/4SuVta+2TMXJhHV8NHwCuyP7cy1IXqRQVucUf8mag1jOZoqkChL23OgR
H3XdqXKAQrdZ6stQUVu4a5G0sBhsHmuIIK0RiTlMzGCuWz/bkAoIAEQ+hLkeuuO6
diei/PP7nOS7/eCfjOYmEbNLUTP5bGb6Ln3PldIJ75gX3uSa7CQ93vx0mKC5OV7/
4QIDAQAB
-----END PUBLIC KEY-----"""


class BitdeerApiError(RuntimeError):
    """Bitdeer 接口返回业务错误。"""

    def __init__(self, message: str, *, code: int | None = None, msg: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.msg = msg


def encrypt_password(plain: str, public_key_pem: str = RSA_PUBLIC_KEY) -> str:
    """按 JSEncrypt 默认方式加密密码：RSA PKCS#1 v1.5 + base64。"""
    key = RSA.import_key(public_key_pem)
    cipher = PKCS1_v1_5.new(key)
    encrypted = cipher.encrypt(plain.encode("utf-8"))
    return base64.b64encode(encrypted).decode("ascii")


class BitdeerAccountApi:
    """注册接口封装。"""

    def __init__(
        self,
        client: ApiClient,
        *,
        service: str = "https://www.bitdeer.ai/auth",
        locale: str = "zh",
        referral_id: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.client = client
        self.service = service
        self.locale = locale
        self.referral_id = referral_id
        self.logger = logger or logging.getLogger(__name__)

    def register(
        self,
        *,
        email: str,
        password_plain: str,
        captcha_code: str,
    ) -> dict:
        """提交注册，成功返回 {"ticket": "TGC-..."}。失败抛 BitdeerApiError。"""
        body = {
            "identifier": email,
            "captcha": captcha_code,
            "type": 2,
            "country": None,
            "password": encrypt_password(password_plain),
            "referralId": self.referral_id,
            "locale": self.locale,
        }
        data = self.client.request_json(
            "POST",
            "/register",
            data=json.dumps(body, separators=(",", ":")),
            referer="https://account.bitdeer.com/",
            extra_headers={
                "content-type": "application/json; charset=utf-8",
                "language": self.locale,
                "source": "web",
            },
        )
        code = data.get("code")
        if code != 2000:
            raise BitdeerApiError(
                f"注册接口返回业务错误 code={code} msg={data.get('msg')}",
                code=code,
                msg=str(data.get("msg") or ""),
            )
        ticket = str(data.get("data") or "")
        if not ticket:
            raise BitdeerApiError("注册成功但响应缺少 ticket", code=code)
        return {"ticket": ticket}

    def get_service_ticket(self, tgc: str) -> str:
        """用注册返回的 TGC 换取 service ticket (ST)，用于跳转 www.bitdeer.ai。

        对应账号中心前端 checkLogin：携带 ``Cookie: CAS_TGC=<tgc>`` 调用
        ``GET /checkLogin?service=<service>``，返回 ``data.serviceTicket``。

        注意：必须用**独立的干净 Session**，不能复用注册时的 self.client。注册请求
        会让后者带上匿名 ``JSESSIONID``，服务端会按该匿名会话识别，忽略 header 里的
        CAS_TGC，导致 ``isLogin=false``。
        """
        from curl_cffi import requests as _requests

        session = _requests.Session(impersonate="chrome146", timeout=30.0)
        # CAS_TGC 写入 cookie jar，让 curl 正确以 Cookie 头发送（domain=bitdeer.com）
        session.cookies.set("CAS_TGC", tgc, domain="bitdeer.com", path="/")
        try:
            resp = session.request(
                "GET",
                "https://account-api.bitdeer.com/checkLogin",
                params={"service": self.service},
                headers={
                    "accept": "application/json",
                    "accept-encoding": "gzip, deflate, br, zstd",
                    "accept-language": "en-US,en;q=0.9",
                    "language": self.locale,
                    "origin": "https://account.bitdeer.com",
                    "referer": "https://account.bitdeer.com/",
                    "source": "web",
                },
            )
            if not (200 <= resp.status_code < 300):
                raise BitdeerApiError(
                    f"checkLogin HTTP {resp.status_code}: {resp.text[:200]}"
                )
            try:
                data = resp.json()
            except ValueError as e:
                raise BitdeerApiError(
                    f"checkLogin 响应不是 JSON: {resp.text[:200]}"
                ) from e
        finally:
            session.close()

        code = data.get("code")
        if code != 2000:
            raise BitdeerApiError(
                f"checkLogin 返回业务错误 code={code} msg={data.get('msg')}",
                code=code,
                msg=str(data.get("msg") or ""),
            )
        d = data.get("data") or {}
        if not d.get("isLogin"):
            raise BitdeerApiError("TGC 无效：checkLogin 未识别到登录态", code=code)
        st = str(d.get("serviceTicket") or "")
        if not st:
            raise BitdeerApiError("checkLogin 成功但响应缺少 serviceTicket", code=code)
        return st
