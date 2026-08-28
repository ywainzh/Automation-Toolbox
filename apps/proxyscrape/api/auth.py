"""注册 / 鉴权 / 邮箱验证码 相关端点。"""

from __future__ import annotations

from apps.proxyscrape.api.base import ApiEndpoint
from shared.core.headers import REFERER_SIGN_UP, REFERER_VERIFY
from shared.core.multipart import encode_multipart
from shared.models.account import Account, RegistrationResult, SubAccount

# 空 body + form-encoded 的 content-type（HAR 中 me / reset-verification-code 如此）
_EMPTY_FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _parse_subaccounts(raw: list | None) -> list[SubAccount]:
    """解析 userData.associatedSubaccounts。"""
    if not raw:
        return []
    return [
        SubAccount(
            account_id=item.get("AccountID", ""),
            account_type=item.get("AccountType", ""),
            label=item.get("label", ""),
        )
        for item in raw
        if isinstance(item, dict)
    ]


def _parse_account(raw: dict) -> Account:
    """解析用户对象（register 的 userData / me 的响应体结构一致）。"""
    return Account(
        id=raw.get("id", ""),
        email=raw.get("email", ""),
        email_verified=bool(raw.get("EmailVerified", False)),
        subaccounts=_parse_subaccounts(raw.get("associatedSubaccounts")),
        created=raw.get("created"),
    )


class AuthApi(ApiEndpoint):
    """注册与鉴权接口。"""

    def register(
        self,
        *,
        email: str,
        password: str,
        cf_turnstile_token: str,
    ) -> RegistrationResult:
        """POST /v2/v4/account/auth/register

        multipart 字段：email、password、cf_turnstile_token。无鉴权。
        成功即赠送 Premium trial 子账户，返回 access_token。
        """
        body = {
            "email": email,
            "password": password,
            "cf_turnstile_token": cf_turnstile_token,
        }
        data = self.client.request_json(
            "POST",
            "/v4/account/auth/register",
            multipart=encode_multipart(body),
            referer=REFERER_SIGN_UP,
        )
        if not data or not data.get("access_token"):
            raise RuntimeError(f"注册失败，响应缺少 access_token: {data}")

        self.logger.info(
            "注册成功: email=%s user_id=%s",
            email,
            data.get("userData", {}).get("id"),
        )
        return RegistrationResult(
            access_token=data["access_token"],
            token_type=data.get("token_type", "bearer"),
            expires_in=data.get("expires_in", 0),
            user=_parse_account(data.get("userData", {})),
        )

    def me(self, *, token: str) -> Account:
        """POST /v2/v4/account/auth/me

        空 body（form-encoded），带 Bearer。响应体即用户对象。
        """
        self.client.set_token(token)
        data = self.client.request_json(
            "POST",
            "/v4/account/auth/me",
            data={},
            extra_headers=_EMPTY_FORM,
            referer=REFERER_VERIFY,
        )
        if not isinstance(data, dict):
            raise RuntimeError(f"me 响应格式异常: {data}")
        return _parse_account(data)

    def reset_verification_code(self, *, token: str) -> bool:
        """POST /v2/v4/account/reset-verification-code

        空 body（form-encoded），带 Bearer。用于触发重发验证邮件。
        """
        self.client.set_token(token)
        data = self.client.request_json(
            "POST",
            "/v4/account/reset-verification-code",
            data={},
            extra_headers=_EMPTY_FORM,
            referer=REFERER_VERIFY,
        )
        ok = bool(data.get("success")) if isinstance(data, dict) else False
        if not ok:
            raise RuntimeError(f"重发验证码失败: {data}")
        self.logger.info("已触发重发验证邮件")
        return ok

    def verify_email(self, *, token: str, verification_code: str) -> bool:
        """POST /v2/v4/account/verify-email

        multipart 字段：verificationCode。带 Bearer。
        """
        self.client.set_token(token)
        data = self.client.request_json(
            "POST",
            "/v4/account/verify-email",
            multipart=encode_multipart({"verificationCode": verification_code}),
            referer=REFERER_VERIFY,
        )
        ok = bool(data.get("success")) if isinstance(data, dict) else False
        if not ok:
            raise RuntimeError(f"邮箱验证失败: {data}")
        self.logger.info("邮箱验证成功")
        return ok
