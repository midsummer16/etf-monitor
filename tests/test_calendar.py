"""Tests for trading calendar, holiday handling, weekly trigger, and payday deferral."""

from datetime import date
from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from etf_monitor.calendar_utils import (
    check_payday_reminder,
    get_effective_payday,
    is_last_trading_day_of_week,
    is_trading_day,
    load_holidays,
)


class CalendarUtilsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.holidays = load_holidays(PROJECT_ROOT / "holidays.yaml")

    def test_holidays_yaml_loaded(self) -> None:
        self.assertIn(date(2025, 1, 1), self.holidays)
        self.assertIn(date(2026, 5, 1), self.holidays)
        self.assertIn(date(2027, 10, 1), self.holidays)

    def test_weekends_always_closed_even_makeup_workdays(self) -> None:
        # 2026-02-14 (Sat) and 2026-10-10 (Sat) were statutory makeup workdays in China,
        # but A-share exchanges remain closed on all weekends.
        self.assertFalse(is_trading_day(date(2026, 2, 14), self.holidays))
        self.assertFalse(is_trading_day(date(2026, 10, 10), self.holidays))
        self.assertFalse(is_trading_day(date(2026, 12, 13), self.holidays))  # Sunday

    def test_statutory_holidays_closed(self) -> None:
        self.assertFalse(is_trading_day(date(2026, 5, 1), self.holidays))
        self.assertFalse(is_trading_day(date(2026, 10, 1), self.holidays))
        self.assertTrue(is_trading_day(date(2026, 12, 11), self.holidays))  # Normal Friday

    def test_last_trading_day_of_week(self) -> None:
        # Normal week: Friday 2026-12-11
        self.assertFalse(is_last_trading_day_of_week(date(2026, 12, 10), self.holidays))
        self.assertTrue(is_last_trading_day_of_week(date(2026, 12, 11), self.holidays))

        # Holiday Friday: 2026-06-19 (Dragon Boat Festival) -> Thursday 2026-06-18
        self.assertTrue(is_last_trading_day_of_week(date(2026, 6, 18), self.holidays))
        self.assertFalse(is_last_trading_day_of_week(date(2026, 6, 19), self.holidays))

        # Holiday Thu+Fri: 2026-10-01 & 2026-10-02 -> Wednesday 2026-09-30
        self.assertTrue(is_last_trading_day_of_week(date(2026, 9, 30), self.holidays))

    def test_payday_deferral_and_dedup(self) -> None:
        # 2026-12-10 is Thursday (trading day) -> effective 2026-12-10
        self.assertEqual(get_effective_payday(2026, 12, 10, self.holidays), date(2026, 12, 10))
        remind, ym, raw = check_payday_reminder(date(2026, 12, 10), 10, self.holidays, None)
        self.assertTrue(remind)
        self.assertEqual(ym, "2026-12")
        self.assertEqual(raw, date(2026, 12, 10))

        # Duplicate prevented once notified
        remind2, _, _ = check_payday_reminder(date(2026, 12, 10), 10, self.holidays, "2026-12")
        self.assertFalse(remind2)

        # 2026-05-10 is Sunday -> deferred to Monday 2026-05-11
        self.assertEqual(get_effective_payday(2026, 5, 10, self.holidays), date(2026, 5, 11))

        # 2026-10-10 is Saturday (makeup workday, market closed) -> deferred to 2026-10-12 Mon
        self.assertEqual(get_effective_payday(2026, 10, 10, self.holidays), date(2026, 10, 12))

        # 2026-01-31 is Saturday -> deferred across month boundary to 2026-02-02 Mon
        self.assertEqual(get_effective_payday(2026, 1, 31, self.holidays), date(2026, 2, 2))
        remind_cross, ym_cross, _ = check_payday_reminder(date(2026, 2, 2), 31, self.holidays, None)
        self.assertTrue(remind_cross)
        self.assertEqual(ym_cross, "2026-01")


if __name__ == "__main__":
    unittest.main()
