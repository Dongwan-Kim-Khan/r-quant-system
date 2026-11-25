"""
US market holiday calendar: NYSE full-day closures must stop entries, stops and
session-date rollovers (previously only weekends and half-days were modelled).
"""
import os
import sys
import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.core.market_time import (
    is_us_eod_window,
    is_us_half_day,
    is_us_regular_hours,
    is_us_trading_day,
    previous_trading_day_for_ticker,
    previous_us_trading_day,
    us_equity_session_date,
    us_market_holidays,
)
from al_sangmoo.domain.risk.autopilot_trader import evaluate_daily_entry_schedule

ET = ZoneInfo("America/New_York")

# Published NYSE full-day closures.
NYSE_PUBLISHED = {
    2022: ["2022-01-17", "2022-02-21", "2022-04-15", "2022-05-30", "2022-06-20",
           "2022-07-04", "2022-09-05", "2022-11-24", "2022-12-26"],
    2025: ["2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26",
           "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25"],
    2026: ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
           "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"],
    2027: ["2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
           "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"],
}


def _et(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


class TestUsMarketHolidayCalendar(unittest.TestCase):

    def test_matches_published_nyse_calendar(self):
        for year, expected in NYSE_PUBLISHED.items():
            got = sorted(d.isoformat() for d in us_market_holidays(year))
            self.assertEqual(got, expected, f"NYSE holidays mismatch for {year}")

    def test_saturday_new_year_is_not_observed_on_friday(self):
        self.assertTrue(is_us_trading_day(date(2021, 12, 31)))

    def test_thanksgiving_2026_is_closed(self):
        tday = _et(2026, 11, 26, 10, 0)
        self.assertFalse(is_us_trading_day(tday.date()))
        self.assertFalse(is_us_regular_hours(tday))
        self.assertFalse(is_us_eod_window(_et(2026, 11, 26, 15, 55)))
        self.assertEqual(us_equity_session_date(tday), "2026-11-25")

    def test_black_friday_is_open_half_day(self):
        bf = _et(2026, 11, 27, 12, 55)
        self.assertTrue(is_us_trading_day(bf.date()))
        self.assertTrue(is_us_half_day(bf.date()))
        self.assertTrue(is_us_regular_hours(bf))
        self.assertTrue(is_us_eod_window(bf))
        self.assertFalse(is_us_regular_hours(_et(2026, 11, 27, 13, 30)))

    def test_observed_july_3_2026_is_closed_not_half_day(self):
        d = date(2026, 7, 3)
        self.assertFalse(is_us_trading_day(d))
        self.assertFalse(is_us_half_day(d))
        self.assertFalse(is_us_regular_hours(_et(2026, 7, 3, 11, 0)))

    def test_session_date_rolls_back_over_holiday_and_weekend(self):
        # Monday after Thanksgiving weekend, pre-open: previous session is Black Friday.
        self.assertEqual(us_equity_session_date(_et(2026, 11, 30, 8, 0)), "2026-11-27")
        # Day after MLK Day, pre-open: previous session is the prior Friday.
        self.assertEqual(us_equity_session_date(_et(2027, 1, 19, 8, 0)), "2027-01-15")
        self.assertEqual(previous_us_trading_day(date(2026, 11, 27)), date(2026, 11, 25))

    def test_previous_trading_day_for_kr_ticker_ignores_us_holidays(self):
        self.assertEqual(previous_trading_day_for_ticker("005930.KS", date(2026, 11, 27)), date(2026, 11, 26))
        self.assertEqual(previous_trading_day_for_ticker("AAPL", date(2026, 11, 27)), date(2026, 11, 25))

    def test_autopilot_entry_window_closed_on_holiday(self):
        res = evaluate_daily_entry_schedule(now=_et(2026, 11, 26, 9, 35))
        self.assertFalse(res["eligible"])
        self.assertEqual(res["reason"], "NON_TRADING_DAY")


if __name__ == "__main__":
    unittest.main()
