from __future__ import annotations

import unittest

from apps.grok.providers.email_code import extract_grok_verification_code
from shared.models.mail import MailMessage


def message(
    content: str,
    *,
    subject: str = "Your xAI verification code",
    content_type: str = "text",
    preview: str = "",
) -> MailMessage:
    return MailMessage(
        id="m1",
        subject=subject,
        from_="no-reply@x.ai",
        preview=preview,
        content_type=content_type,
        content=content,
        received_at="2026-08-28 10:15:00",
        is_read=False,
    )


class GrokEmailCodeTests(unittest.TestCase):
    def test_extracts_real_xai_numeric_code(self):
        # 线上实测样本：码是纯数字，且只在主题里带 "code:" 锚点
        mail = message(
            "Validate your email Hi, Thank you for creating a SpaceXAI account. "
            "Please use the code below to validate your email address. 343-197 "
            "If you did not create a new account, please ignore this email.",
            subject="SpaceXAI confirmation code: 343-197",
        )
        self.assertEqual(extract_grok_verification_code([mail]), "343-197")

    def test_extracts_code_from_subject(self):
        mail = message("", subject="XSB-802 xAI verification")
        self.assertEqual(extract_grok_verification_code([mail]), "XSB-802")

    def test_extracts_code_from_body(self):
        mail = message("Your verification code: QO7-TUD")
        self.assertEqual(extract_grok_verification_code([mail]), "QO7-TUD")

    def test_ignores_template_class_names(self):
        # per-100 / max-100 与验证码同形，靠 xAI 上下文区分真码
        mail = message(
            '<div class="per-100 max-100"><p>Your xAI code is <b>K3M-9XZ</b></p></div>',
            content_type="html",
        )
        self.assertEqual(extract_grok_verification_code([mail]), "K3M-9XZ")

    def test_prefers_verification_mail_over_others(self):
        noise = message("welcome aboard", subject="Welcome to something")
        real = message("code ABC-123 xAI", subject="Your xAI verification code")
        self.assertEqual(extract_grok_verification_code([noise, real]), "ABC-123")

    def test_falls_back_to_digit_code(self):
        mail = message("Your verification code: 481902")
        self.assertEqual(extract_grok_verification_code([mail]), "481902")

    def test_returns_none_without_code(self):
        mail = message("no code here", subject="Newsletter")
        self.assertIsNone(extract_grok_verification_code([mail]))

    def test_uppercases_lowercase_code(self):
        mail = message("your xAI code is k3m-9xz")
        self.assertEqual(extract_grok_verification_code([mail]), "K3M-9XZ")


if __name__ == "__main__":
    unittest.main()
