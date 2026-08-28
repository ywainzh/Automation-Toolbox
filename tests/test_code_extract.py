from __future__ import annotations

import unittest

from shared.models.mail import MailMessage
from shared.providers.email_verification.code_extract import (
    extract_verification_code,
    strip_html,
    subject_matches_verify,
)


def msg(subject: str, content: str, *, preview: str = "", content_type: str = "text") -> MailMessage:
    return MailMessage(
        id="m1",
        subject=subject,
        from_="x",
        preview=preview,
        content_type=content_type,
        content=content,
        received_at="2026-08-09T00:00:00Z",
        is_read=False,
    )


class StripHtmlTests(unittest.TestCase):
    def test_removes_tags_and_scripts(self):
        raw = "<html><script>var x=1;</script><body>你的验证码是 <b>123</b></body></html>"
        self.assertEqual(strip_html(raw), "你的验证码是 123")

    def test_unescape_entities(self):
        raw = "<p>验证码 &amp; 确认 &#49;&#50;</p>"
        self.assertEqual(strip_html(raw), "验证码 & 确认 12")

    def test_empty(self):
        self.assertEqual(strip_html(""), "")


class SubjectFilterTests(unittest.TestCase):
    def test_english_verify(self):
        self.assertTrue(subject_matches_verify("Your verification code"))
        self.assertTrue(subject_matches_verify("Verify your account"))
        self.assertTrue(subject_matches_verify("Confirmation required"))

    def test_chinese_verify(self):
        self.assertTrue(subject_matches_verify("验证码"))
        self.assertTrue(subject_matches_verify("激活码"))
        self.assertTrue(subject_matches_verify("账号激活"))

    def test_non_verify(self):
        self.assertFalse(subject_matches_verify("Your subscription is expiring"))
        self.assertFalse(subject_matches_verify("OpenAI Access Deactivated"))


class ExtractCodeTests(unittest.TestCase):
    def test_verification_code_in_subject_line(self):
        m = msg(
            "Your verification code",
            "Your verification code is: 1cf623a317. It expires in 10 minutes.",
        )
        self.assertEqual(extract_verification_code([m]), "1cf623a317")

    def test_code_with_anchor_after_word(self):
        m = msg("test", "验证码：1cf623a317 请勿泄露")
        self.assertEqual(extract_verification_code([m]), "1cf623a317")

    def test_html_content(self):
        m = msg(
            "Your verification code",
            "<html><body>Code: <strong>1cf623a317</strong></body></html>",
            content_type="html",
        )
        self.assertEqual(extract_verification_code([m]), "1cf623a317")

    def test_preview_fallback(self):
        m = msg("Verification", "no code here", preview="code is 1cf623a317")
        self.assertEqual(extract_verification_code([m]), "1cf623a317")

    def test_verify_subject_priority(self):
        unrelated = msg("Weekly digest", "report 1a2b3c4d5e")
        related = msg("Your verification code", "your code is a1b2c3d4e5")
        self.assertEqual(
            extract_verification_code([unrelated, related]), "a1b2c3d4e5"
        )

    def test_filters_pure_digit(self):
        m = msg("Verification", "phone: 1234567890")
        self.assertIsNone(extract_verification_code([m]))

    def test_filters_pure_hex_32(self):
        m = msg("Verification", "hash: abcdef0123456789abcdef0123456789")
        # 32 位 hex 里没有独立的 10 位子串被误抓（前后边界阻止）
        self.assertIsNone(extract_verification_code([m]))

    def test_no_code(self):
        m = msg("Hello", "just a greeting")
        self.assertIsNone(extract_verification_code([m]))

    def test_empty_list(self):
        self.assertIsNone(extract_verification_code([]))

    def test_multiple_messages_first_win(self):
        m1 = msg("Verification", "code: a1b2c3d4e5")
        m2 = msg("Verification", "code: f6g7h8i9j0")
        self.assertEqual(extract_verification_code([m1, m2]), "a1b2c3d4e5")

    def test_code_like_requires_letter_and_digit(self):
        # 纯字母 10 位不放行
        m = msg("Verification", "code: abcdefghij")
        self.assertIsNone(extract_verification_code([m]))


if __name__ == "__main__":
    unittest.main()
