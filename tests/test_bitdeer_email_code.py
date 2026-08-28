from __future__ import annotations

import unittest

from apps.bitdeer.providers.email_code import extract_bitdeer_verification_code
from shared.models.mail import MailMessage
from shared.providers.email_verification.code_extract import extract_verification_code


def message(content: str, *, content_type: str = "text") -> MailMessage:
    return MailMessage(
        id="m1",
        subject="Your verification code",
        from_="no-reply@bitdeer.com",
        preview="",
        content_type=content_type,
        content=content,
        received_at="2026-08-27 15:04:17",
        is_read=False,
    )


class BitdeerEmailCodeTests(unittest.TestCase):
    def test_extracts_six_digit_code_from_html_reported_as_text(self):
        mail = message("<div>Your verification code is <b>577721</b></div>")
        self.assertEqual(extract_bitdeer_verification_code([mail]), "577721")

    def test_ignores_ten_character_asset_token(self):
        mail = message("asset 1cf623a317; verification code: 577721")
        self.assertEqual(extract_bitdeer_verification_code([mail]), "577721")

    def test_proxyscrape_extractor_remains_ten_character(self):
        mail = message("verification code: 1cf623a317")
        self.assertEqual(extract_verification_code([mail]), "1cf623a317")


if __name__ == "__main__":
    unittest.main()
