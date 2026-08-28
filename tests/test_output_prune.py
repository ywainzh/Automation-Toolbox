from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

import main as main_mod
from shared.models.account import Account, RegistrationResult, SubAccount


def _registration(email: str) -> RegistrationResult:
    return RegistrationResult(
        access_token=f"token-{email}",
        token_type="Bearer",
        expires_in=3600,
        user=Account(
            id=f"uid-{email.split('@')[0]}",
            email=email,
            email_verified=True,
            subaccounts=[
                SubAccount(
                    account_id=f"acc-{email.split('@')[0]}",
                    account_type="premium",
                    label="",
                )
            ],
        ),
    )


def _result(email: str):
    class P:
        url = f"http://u:p@1.2.3.4:80"

    overview = type(
        "O", (), {"datacenter_shared": type("D", (), {"proxy_username": "u", "proxy_password": "p"})()}
    )()
    return type(
        "R",
        (),
        {
            "registration": _registration(email),
            "overview": overview,
            "proxies": [P()],
            "account_id": f"acc-{email}",
        },
    )


class WriteOutputTests(unittest.TestCase):
    def test_writes_into_date_subdir(self):
        with tempfile.TemporaryDirectory() as d:
            path = main_mod._write_output(
                _result("dylan123@x.com"), d, now=datetime(2026, 8, 15, 12, 0)
            )
            p = Path(path)
            self.assertEqual(p.parent.name, "0815")  # 8/15 -> 0815
            self.assertEqual(p.name, "dylan123_proxies_http.txt")
            self.assertEqual(p.read_text(encoding="utf-8"), "http://u:p@1.2.3.4:80\n")
            self.assertEqual(p.parent, Path(d) / "0815")

    def test_writes_appended_on_same_day(self):
        with tempfile.TemporaryDirectory() as d:
            p1 = main_mod._write_output(
                _result("a@x.com"), d, now=datetime(2026, 8, 15, 9, 0)
            )
            p2 = main_mod._write_output(
                _result("b@x.com"), d, now=datetime(2026, 8, 15, 18, 0)
            )
            self.assertEqual(Path(p1).parent, Path(p2).parent)
            self.assertEqual(sorted(x.name for x in Path(d).iterdir()), ["0815"])


class ParseMmddTests(unittest.TestCase):
    def test_same_year(self):
        today = datetime(2026, 8, 15, 12, 0)
        self.assertEqual(main_mod._parse_mmdd("0815", today), date(2026, 8, 15))
        self.assertEqual(main_mod._parse_mmdd("0701", today), date(2026, 7, 1))
        self.assertEqual(main_mod._parse_mmdd("0814", today), date(2026, 8, 14))

    def test_future_mmdd_rolls_previous_year(self):
        # 8 月 15 日看到的 `1225` 属于去年 12 月 25 日（今年还没到）
        today = datetime(2026, 8, 15, 12, 0)
        self.assertEqual(main_mod._parse_mmdd("1225", today), date(2025, 12, 25))

    def test_cross_year_recent_dec_folder_kept(self):
        # 1 月初看到的 `1231` 是去年 12 月 31 日（最近），不是今年未来
        today = datetime(2026, 1, 5, 12, 0)
        self.assertEqual(main_mod._parse_mmdd("1231", today), date(2025, 12, 31))
        self.assertEqual(main_mod._parse_mmdd("0104", today), date(2026, 1, 4))

    def test_rejects_invalid(self):
        today = datetime(2026, 8, 15, 12, 0)
        self.assertIsNone(main_mod._parse_mmdd("9999", today))  # 非法月份
        self.assertIsNone(main_mod._parse_mmdd("abcd", today))
        self.assertIsNone(main_mod._parse_mmdd("", today))


class PruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make(self, name: str) -> Path:
        p = self.root / name
        p.mkdir()
        (p / "x.txt").write_text("http://u:p@1.2.3.4:80\n", encoding="utf-8")
        return p

    def test_prunes_older_than_7_days(self):
        today = datetime(2026, 8, 15, 12, 0)
        self._make("0801")  # 14 天前 -> 删除
        self._make("0808")  # 7 天前  保留（>= cutoff）
        self._make("0815")  # 今天   保留
        removed = main_mod._prune_old_output_dirs(
            str(self.root), 7, now=today
        )
        self.assertEqual(removed, 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["0808", "0815"])

    def test_keeps_non_date_dirs(self):
        self._make("0801")  # 14 天前 -> 删（仍识别为日期目录）
        self._make("notes")
        self._make("2026-08-01")
        removed = main_mod._prune_old_output_dirs(
            str(self.root), 7, now=datetime(2026, 8, 15, 12, 0)
        )
        self.assertEqual(removed, 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["2026-08-01", "notes"])

    def test_cross_year_prunes_last_year_dirs(self):
        # 1 月 5 日：`1201` 是去年 12 月 1 日（35 天前）-> 删
        # `1231` 是去年 12 月 31 日（5 天前）-> 保留
        # `0104`（昨天）-> 保留
        self._make("1201")
        self._make("1231")
        self._make("0104")
        removed = main_mod._prune_old_output_dirs(
            str(self.root), 7, now=datetime(2026, 1, 5, 12, 0)
        )
        self.assertEqual(removed, 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["0104", "1231"])

    def test_retention_zero_disables(self):
        self._make("0801")
        removed = main_mod._prune_old_output_dirs(
            str(self.root), 0, now=datetime(2026, 8, 15, 12, 0)
        )
        self.assertEqual(removed, 0)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["0801"])

    def test_missing_base_no_error(self):
        removed = main_mod._prune_old_output_dirs(
            str(self.root / "nonexistent"), 7, now=datetime(2026, 8, 15, 12, 0)
        )
        self.assertEqual(removed, 0)

    def test_cutoff_boundary_keeps_7_days_ago(self):
        """今天 8/15、保留 7 天：0808（7 天前）保留，0807（8 天前）删除。"""
        self._make("0808")
        self._make("0807")
        removed = main_mod._prune_old_output_dirs(
            str(self.root), 7, now=datetime(2026, 8, 15, 12, 0)
        )
        self.assertEqual(removed, 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["0808"])


if __name__ == "__main__":
    unittest.main()
