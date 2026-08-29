"""xAI（Grok）邮件验证码提取规则。

xAI 的验证码是「3 位-3 位」字母数字组合，线上实测为纯数字（主题
``SpaceXAI confirmation code: 343-197``），但不能假定一定含字母。
Cloud Mail 会把邮件的完整 HTML 塞进正文，而模板里的 ``per-100``、``max-100``
这类 class 名同样匹配该形状，直接取第一个匹配会拿到假码，因此按三层优先级
逐级降级提取：主题+正文强模式 → 全文上下文打分 → 纯数字兜底。
"""

from __future__ import annotations

import html
import re

from shared.models.mail import MailMessage
from shared.providers.email_verification.code_extract import strip_html

_CODE_RE = re.compile(r"\b([A-Za-z0-9]{3}-[A-Za-z0-9]{3})\b")
_STRONG_PATTERNS = (
    re.compile(
        r"(?:verification|security|confirm(?:ation)?)\s+code[:\s]+"
        r"([A-Za-z0-9]{3}-[A-Za-z0-9]{3})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b([A-Za-z0-9]{3}-[A-Za-z0-9]{3})\b\s*xAI\b", re.IGNORECASE),
    re.compile(r"\bxAI\b[^\n]{0,48}?\b([A-Za-z0-9]{3}-[A-Za-z0-9]{3})\b", re.IGNORECASE),
)
_DIGIT_PATTERNS = (
    re.compile(r"verification\s+code[:\s]+(\d{4,8})", re.IGNORECASE),
    re.compile(r"your\s+code[:\s]+(\d{4,8})", re.IGNORECASE),
    re.compile(r"confirm(?:ation)?\s+code[:\s]+(\d{4,8})", re.IGNORECASE),
    re.compile(r"验证码[：:\s]+(\d{4,8})"),
)

# 邮件模板里高频出现的「三字母-三数字」左词，如 per-100 / max-100
_BAD_LEFT = frozenset({
    "per", "max", "min", "top", "all", "col", "row", "box", "pad", "gap",
    "pre", "sub", "new", "old", "use", "set", "get", "app", "web", "api",
    "css", "img", "src", "div", "btn", "nav", "tab", "mod", "pop", "tip",
    "tag", "key", "val", "num", "pct", "eml", "htm", "pdf", "png", "jpg",
    "gif", "svg", "one", "two", "low", "mid", "end", "fit", "fix", "var",
})
_CONTEXT_BONUS = (
    ("xai", 8), ("grok", 8), ("verification", 6), ("security code", 6),
    ("验证码", 6), ("确认码", 6), ("verify", 5), ("one-time", 5),
    ("one time", 5), ("your code", 5), ("code is", 4), ("code:", 4),
)
_CONTEXT_PENALTY = ("class=", "stylesheet", "width:", "percent", "padding", "margin")
_VERIFY_WORDS = ("xai", "grok", "verification", "verify", "code", "验证码", "验证")
_LOOKS_HTML_RE = re.compile(r"<(div|span|p|br|table|a|img)[\s>]", re.IGNORECASE)


def _body_text(message: MailMessage) -> str:
    content = message.content or ""
    if message.content_type == "html" or _LOOKS_HTML_RE.search(content):
        return strip_html(content)
    return html.unescape(content)


def _is_plausible(code: str) -> bool:
    """排除邮件模板伪码。

    真码可能是纯数字（343-197）也可能含字母（XSB-802），所以不能按字符类整
    类排除，只拦模板常见左词（per-100 / max-100）。
    """
    left, sep, right = str(code or "").strip().partition("-")
    if not sep or len(left) != 3 or len(right) != 3:
        return False
    if not (left.isalnum() and right.isalnum()):
        return False
    return not (left.isalpha() and right.isdigit() and left.lower() in _BAD_LEFT)


def _score(code: str, hay: str, index: int) -> int:
    """按候选码周围 48 字符的上下文打分，靠近 xAI/验证码字样的优先。"""
    window = hay[max(0, index - 48): index + len(code) + 48].lower()
    score = 0
    for keyword, points in _CONTEXT_BONUS:
        if keyword in window:
            score += points
    for keyword in _CONTEXT_PENALTY:
        if keyword in window:
            score -= 4
    return score


def _extract(subject: str, body: str) -> str | None:
    hay = f"{subject}\n{body}"
    for pattern in _STRONG_PATTERNS:
        match = pattern.search(hay)
        if match and _is_plausible(match.group(1)):
            return match.group(1).upper()

    best, best_score = None, 0
    for match in _CODE_RE.finditer(hay):
        candidate = match.group(1)
        if not _is_plausible(candidate):
            continue
        current = _score(candidate, hay, match.start())
        if best is None or current > best_score:
            best, best_score = candidate, current
    if best:
        return best.upper()

    for pattern in _DIGIT_PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(1)
    return None


def extract_grok_verification_code(messages: list[MailMessage]) -> str | None:
    """返回最新一封 xAI 验证邮件里的验证码（形如 ``343-197``）。"""
    related = [
        message for message in messages
        if any(word in (message.subject or "").lower() for word in _VERIFY_WORDS)
    ]
    ordered = related + [message for message in messages if message not in related]
    for message in ordered:
        code = _extract(message.subject or "", f"{message.preview or ''}\n{_body_text(message)}")
        if code:
            return code
    return None


__all__ = ["extract_grok_verification_code"]
