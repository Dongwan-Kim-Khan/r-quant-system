"""
The confirmed previous-session feed must be rebuilt by the running server
whenever it is up outside US regular hours (the PC is often off at the old
fixed 12:30 KST job time), and the AutoPilot must not give up a session while
that rebuild is still running.
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.interfaces.api import eod_feed_keeper as keeper_mod
from al_sangmoo.interfaces.api.eod_feed_keeper import (
    ConfirmedEodFeedKeeper,
    confirmed_feed_status,
    refresh_window_open,
)

ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")


def _et(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def _confirmed_feed(signal_day: str) -> dict:
    rows = [{"ticker": "XOM", "bar_date": signal_day, "close": 110.0}]
    canonical = json.dumps(sorted(rows, key=lambda r: r["ticker"]), sort_keys=True, separators=(",", ":"))
    return {
        "signal_session_date": signal_day,
        "signal_is_eod_confirmed": True,
        "signal_source_rows": rows,
        "signal_source_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


class _FeedDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.feed_path = os.path.join(self._tmp.name, "dashboard_data.eod.json")

    def tearDown(self):
        self._tmp.cleanup()

    def write_feed(self, signal_day: str):
        with open(self.feed_path, "w", encoding="utf-8") as fh:
            json.dump(_confirmed_feed(signal_day), fh)


class TestRefreshWindow(unittest.TestCase):
    def test_only_outside_regular_hours_and_after_the_close_settles(self):
        self.assertFalse(refresh_window_open(_et(2026, 11, 25, 10, 30)))  # regular session
        self.assertFalse(refresh_window_open(_et(2026, 11, 25, 16, 30)))  # bar still settling
        self.assertTrue(refresh_window_open(_et(2026, 11, 25, 17, 5)))
        self.assertTrue(refresh_window_open(_et(2026, 11, 26, 12, 0)))  # Thanksgiving: closed
        self.assertTrue(refresh_window_open(_et(2026, 11, 27, 8, 0)))  # pre-open
        # Black Friday closes at 13:00 ET.
        self.assertFalse(refresh_window_open(_et(2026, 11, 27, 13, 30)))
        self.assertTrue(refresh_window_open(_et(2026, 11, 27, 14, 5)))

    def test_korean_evening_before_the_open_is_a_refresh_window(self):
        # 22:00 KST on a winter trading day is 08:00 ET, before the 09:30 ET open.
        self.assertTrue(refresh_window_open(datetime(2026, 11, 27, 22, 0, tzinfo=KST)))
        self.assertFalse(refresh_window_open(datetime(2026, 11, 27, 23, 40, tzinfo=KST)))


class TestConfirmedFeedStatus(_FeedDirMixin, unittest.TestCase):
    def test_holiday_needs_the_last_session_before_it(self):
        self.write_feed("2026-11-24")
        st = confirmed_feed_status(_et(2026, 11, 26, 12, 0), self.feed_path)
        self.assertFalse(st["fresh"])
        self.assertEqual(st["reason"], "STALE_EOD_FEED")
        self.assertEqual(st["need_signal_date"], "2026-11-25")
        self.assertEqual(st["entry_session_date"], "2026-11-27")

        self.write_feed("2026-11-25")
        self.assertTrue(confirmed_feed_status(_et(2026, 11, 26, 12, 0), self.feed_path)["fresh"])

    def test_previous_session_feed_serves_the_open_and_the_whole_session(self):
        self.write_feed("2026-11-24")
        self.assertTrue(confirmed_feed_status(_et(2026, 11, 25, 8, 0), self.feed_path)["fresh"])
        self.assertTrue(confirmed_feed_status(_et(2026, 11, 25, 10, 30), self.feed_path)["fresh"])
        # After the close settles, the next entry (Black Friday) needs 11-25.
        self.assertFalse(confirmed_feed_status(_et(2026, 11, 25, 17, 5), self.feed_path)["fresh"])

    def test_missing_feed_is_stale(self):
        st = confirmed_feed_status(_et(2026, 11, 26, 12, 0), self.feed_path)
        self.assertFalse(st["fresh"])
        self.assertEqual(st["reason"], "CONFIRMED_EOD_FEED_MISSING")


class TestKeeperTick(_FeedDirMixin, unittest.IsolatedAsyncioTestCase):
    def _keeper(self, scan, **kw):
        return ConfirmedEodFeedKeeper(run_scan=scan, feed_path=self.feed_path, **kw)

    async def test_stale_feed_outside_market_hours_is_rebuilt_once(self):
        self.write_feed("2026-11-24")

        async def scan():
            self.write_feed("2026-11-25")
            return True

        scan_mock = AsyncMock(side_effect=scan)
        keeper = self._keeper(scan_mock)
        res = await keeper.tick(now=_et(2026, 11, 26, 9, 0), now_ts=1000.0)
        self.assertEqual(res["action"], "REFRESHED")
        self.assertEqual(res["have_signal_date"], "2026-11-25")
        res = await keeper.tick(now=_et(2026, 11, 26, 9, 5), now_ts=1300.0)
        self.assertEqual(res["action"], "NONE")
        self.assertEqual(scan_mock.await_count, 1)

    async def test_no_rebuild_during_regular_hours(self):
        self.write_feed("2026-11-20")
        scan_mock = AsyncMock(return_value=True)
        res = await self._keeper(scan_mock).tick(now=_et(2026, 11, 25, 10, 30), now_ts=1000.0)
        self.assertEqual(res["action"], "WAIT_FOR_CLOSED_MARKET")
        scan_mock.assert_not_awaited()

    async def test_unconfirmed_rebuild_backs_off_then_gives_up(self):
        self.write_feed("2026-11-24")
        scan_mock = AsyncMock(return_value=True)  # rebuild never confirms 11-25
        keeper = self._keeper(scan_mock, retry_after_sec=1800, max_attempts=2)
        now = _et(2026, 11, 26, 9, 0)
        self.assertEqual((await keeper.tick(now=now, now_ts=0.0))["action"], "REFRESH_NOT_CONFIRMED")
        self.assertEqual((await keeper.tick(now=now, now_ts=600.0))["action"], "RETRY_BACKOFF")
        self.assertEqual((await keeper.tick(now=now, now_ts=1800.0))["action"], "REFRESH_NOT_CONFIRMED")
        self.assertEqual((await keeper.tick(now=now, now_ts=9999.0))["action"], "GAVE_UP")
        self.assertEqual(scan_mock.await_count, 2)

    async def test_busy_scanner_does_not_count_as_an_attempt(self):
        self.write_feed("2026-11-24")
        scan_mock = AsyncMock(return_value=False)
        keeper = self._keeper(scan_mock, max_attempts=1)
        now = _et(2026, 11, 26, 9, 0)
        self.assertEqual((await keeper.tick(now=now, now_ts=0.0))["action"], "SCAN_ALREADY_RUNNING")
        self.assertEqual((await keeper.tick(now=now, now_ts=1.0))["action"], "SCAN_ALREADY_RUNNING")
        self.assertEqual(scan_mock.await_count, 2)


class TestRunScanIfIdle(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        from al_sangmoo.interfaces.api.routers import scanner

        scanner.set_is_scanning(False)

    async def test_skips_when_a_scan_is_already_running(self):
        from al_sangmoo.interfaces.api.routers import scanner

        with patch.object(scanner, "_run_background_scan_pipeline", new=AsyncMock()) as pipeline:
            scanner.set_is_scanning(True)
            self.assertFalse(await scanner.run_scan_if_idle())
            pipeline.assert_not_awaited()

            scanner.set_is_scanning(False)
            self.assertTrue(await scanner.run_scan_if_idle())
            pipeline.assert_awaited_once()


class TestAutopilotWaitsForFeedRefresh(_FeedDirMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import db_manager
        from al_sangmoo.domain.risk import exit_cooldown

        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmp.name, "autopilot.db")
        db_manager.init_database()
        exit_cooldown.clear()

    async def asyncTearDown(self):
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db

    async def _cycle(self, refresh_in_progress: bool):
        from al_sangmoo.domain.risk import autopilot_trader as ap

        trader = ap.AutoPilotTrader(check_interval_seconds=10)
        trader.set_enabled(True)
        with patch.object(ap, "CONFIRMED_EOD_JSON", self.feed_path), \
             patch.object(ap, "_eod_feed_refresh_in_progress", return_value=refresh_in_progress):
            return await trader.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=True,
                now=_et(2026, 11, 27, 9, 35),
            )

    async def test_stale_feed_during_refresh_is_retried_not_claimed(self):
        from al_sangmoo.infrastructure.persistence import has_autopilot_entry_session

        self.write_feed("2026-11-24")
        res = await self._cycle(refresh_in_progress=True)
        self.assertEqual(res["reason"], "EOD_FEED_REFRESH_IN_PROGRESS")
        self.assertFalse(has_autopilot_entry_session("2026-11-27"))

        res = await self._cycle(refresh_in_progress=False)
        self.assertEqual(res["reason"], "STALE_EOD_FEED")
        self.assertTrue(has_autopilot_entry_session("2026-11-27"))


class TestServerStartsKeeper(unittest.TestCase):
    def test_lifespan_starts_and_stops_the_keeper(self):
        with open(os.path.join(PROJECT_ROOT, "server.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("default_eod_feed_keeper.start()", src)
        self.assertIn("default_eod_feed_keeper.stop()", src)
        self.assertIn("run_scan_if_idle", src)
        self.assertIs(keeper_mod.default_eod_feed_keeper.__class__, ConfirmedEodFeedKeeper)


if __name__ == "__main__":
    unittest.main()
