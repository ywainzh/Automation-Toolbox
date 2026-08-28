"""从微软邮箱邮件中提取 ProxyScrape 注册验证码。

纯函数、无网络，便于单元测试。策略：
1. 按邮件主题是否含验证码关键词分组，命中组优先；
2. 对每条邮件，从主题+预览+正文组成的文本池提取 10 位字母数字 token；
3. 优先用"关键词锚定"（验证码 紧邻 token），失败再裸扫；
4. 过滤掉不可能是验证码的候选（纯数字、被截断的 hex 子串等）。

ProxyScrape 验证码格式：10 位小写字母数字，如 ``1cf623a317``。
"""

from __future__ import annotations

import html as _html
import re

from shared.models.mail import MailMessage

# 恰好 10 位字母数字，前后不能夹在其他字母数字中间（避免截取 32 位 hex 子串）。
_CODE_RE = re.compile(r"(?<![a-z0-9])[a-z0-9]{10}(?![a-z0-9])", re.IGNORECASE)

# 验证码关键词（中英文），用于主题过滤与正文锚定。
_VERIFY_WORDS = (
    "verification code",
    "verification",
    "verify",
    "verif",
    "confirmation",
    "confirm",
    "code",
    "验证码",
    "激活码",
    "验证",
    "激活",
)

# 关键词锚定：关键词后紧跟（可选分隔符）的 10 位 token。
_ANCHOR_RE = re.compile(
    r"(?:\bverification\s+code\b|\bverification\b|\bverify\b|\bcode\b|"
    r"验证码|激活码|验证|激活)"
    r"[^a-z0-9]{0,12}\b(?P<code>[a-z0-9]{10})\b",
    re.IGNORECASE,
)

# 邮件正文里的 script/style 块，先移除再解析标签。
_STYLE_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_STYLE_RE2 = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_MIN_DIGITS = 1    # 验证码至少含 1 个数字
_MIN_LETTERS = 1   # 验证码至少含 1 个字母


def strip_html(raw: str) -> str:
    """移除 HTML 标签与 script/style，返回纯文本。"""
    if not raw:
        return ""
    text = _STYLE_RE.sub(" ", raw)
    text = _STYLE_RE2.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = _html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def subject_matches_verify(subject: str) -> bool:
    """邮件主题是否包含验证码关键词。"""
    lowered = (subject or "").lower()
    return any(word in lowered for word in _VERIFY_WORDS)


def _is_code_like(token: str) -> bool:
    """候选是否为合理验证码：含数字+字母，非纯数字/纯字母。"""
    digits = sum(1 for ch in token if ch.isdigit())
    letters = sum(1 for ch in token if ch.isalpha())
    return digits >= _MIN_DIGITS and letters >= _MIN_LETTERS


def _candidates_from_text(text: str) -> list[str]:
    """从一段文本提取候选验证码（关键词锚定优先，失败裸扫）。"""
    if not text:
        return []
    anchored = _ANCHOR_RE.findall(text)
    if anchored:
        return [t for t in anchored if _is_code_like(t)]
    return [t for t in _CODE_RE.findall(text) if _is_code_like(t)]


def _text_pool(msg: MailMessage) -> str:
    """构建一条邮件的文本池：主题 + 预览 + 正文。"""
    if msg.content_type == "html":
        body = strip_html(msg.content)
    else:
        body = _html.unescape(msg.content or "")
    return " ".join(
        part for part in (msg.subject or "", msg.preview or "", body) if part
    )


def extract_verification_code(messages: list[MailMessage]) -> str | None:
    """从邮件列表提取 ProxyScrape 验证码。

    优先处理主题含验证码关键词的邮件；同一邮件内关键词锚定优先。
    返回第一个通过过滤的候选；无则返回 None。
    """
    verified = [m for m in messages if subject_matches_verify(m.subject)]
    ordered = verified + [m for m in messages if not subject_matches_verify(m.subject)]
    for msg in ordered:
        code = _candidates_from_text(_text_pool(msg))
        if code:
            return code[0].lower()
    return None


__all__ = [
    "strip_html",
    "subject_matches_verify",
    "extract_verification_code",
]
