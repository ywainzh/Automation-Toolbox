"""Bitdeer 邮件验证码提取规则。"""
from __future__ import annotations

import html
import re

from shared.models.mail import MailMessage
from shared.providers.email_verification.code_extract import strip_html

_CODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
_ANCHOR_RE = re.compile(
    r"(?:\bverification\s+code\b|\bverification\b|\bverify\b|\bcode\b|"
    r"验证码|验证)[^0-9]{0,20}(?P<code>\d{6})(?!\d)",
    re.IGNORECASE,
)
_VERIFY_WORDS = ("verification code", "verification", "verify", "code", "验证码", "验证")
_LOOKS_HTML_RE = re.compile(r"<(div|span|p|br|table|a|img)[\s>]", re.IGNORECASE)


def _text_pool(message: MailMessage) -> str:
    content = message.content or ""
    if message.content_type == "html" or _LOOKS_HTML_RE.search(content):
        body = strip_html(content)
    else:
        body = html.unescape(content)
    return " ".join(
        part for part in (message.subject or "", message.preview or "", body) if part
    )


def _candidates(text: str) -> list[str]:
    anchored = _ANCHOR_RE.findall(text or "")
    if anchored:
        return list(dict.fromkeys(anchored))
    return _CODE_RE.findall(text or "")


def extract_bitdeer_verification_code(messages: list[MailMessage]) -> str | None:
    """Return the newest Bitdeer six-digit verification code."""
    related = [
        message for message in messages
        if any(word in (message.subject or "").lower() for word in _VERIFY_WORDS)
    ]
    ordered = related + [message for message in messages if message not in related]
    for message in ordered:
        candidates = _candidates(_text_pool(message))
        if candidates:
            return candidates[0]
    return None


__all__ = ["extract_bitdeer_verification_code"]
