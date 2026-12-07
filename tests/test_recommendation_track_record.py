"""
The recommendation track record (`trades` table: dashboard KPIs, daily history).

Defects this file pins (2026-12-07):

1. Every archived recommendation was re-priced with the short-side formula, because
   only rows typed 'BULL' used the long one and the archive retypes the day's rows to
   DUAL_5_STAR / STRAT1_PULLBACK / STRAT2_SNIPER. A pick that rose 7% was closed as a
   -7% stop, and the dashboard win rate read 0.0%.
2. Nothing fed the table unless a separate 12:30 job ran; the server only refreshed
   the feed. The EOD feed keeper now records each confirmed session once.

The record is replayed from the recommendation itself under the live C-2 exit rules,
so it must give the same answer however often it runs.
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import al_sangmoo_daily_bot as bot
from al_sangmoo.domain.quant.forward_tracking import (
    STATUS_EXPIRED,
    STATUS_OPEN,
    STATUS_PROFIT,
    STATUS_STOP,
    TRACKING_MAX_SESSIONS,
    replay_recommendation,
)
from al_sangmoo.infrastructure import persistence, recommendation_tracker as tracker
from al_sangmoo.interfaces.api import eod_feed_keeper as keeper_mod
from al_sangmoo.interfaces.api.eod_feed_keeper import ConfirmedEodFeedKeeper

ET = ZoneInfo("America/New_York")
REC_DATE = "2026-11-23"  # a Monday; the test bars run on from here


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
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.feed_path = os.path.join(self._tmp.name, "dashboard_data.eod.json")

    def tearDown(self):
        self._tmp.cleanup()
        super().tearDown()

    def write_feed(self, signal_day: str):
        with open(self.feed_path, "w", encoding="utf-8") as fh:
            json.dump(_confirmed_feed(signal_day), fh)


def _bars(closes, first_day=REC_DATE, highs=None, lows=None, opens=None, kijun=0.0, atr=0.0, splits=None):
    days = pd.bdate_range(start=first_day, periods=len(closes))
    frame = pd.DataFrame(
        {
            "Open": opens or closes, "High": highs or closes, "Low": lows or closes, "Close": closes,
            "Kijun": kijun, "ATR14": atr,
        },
        index=days,
    )
    if splits is not None:
        frame["Stock Splits"] = splits
    return frame


class TestReplayRules(unittest.TestCase):
    def test_a_rising_recommendation_is_a_gain_not_a_stop(self):
        # The row that exposed the bug: 249.59 -> 269.11 was stored as -7.82% CLOSED_STOP.
        out = replay_recommendation(REC_DATE, 249.59, _bars([255.0, 262.0, 269.11]))
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertAlmostEqual(out["pnl_pct"], 7.82, places=2)
        self.assertAlmostEqual(out["max_gain_pct"], 7.82, places=2)
        self.assertEqual(out["current_price"], 269.11)
        self.assertEqual(out["days_active"], 3)
        self.assertIsNone(out["exit_date"])

    def test_a_close_at_minus_seven_is_an_eod_stop_and_ends_the_replay(self):
        out = replay_recommendation(REC_DATE, 100.0, _bars([98.0, 92.9, 120.0], lows=[97.5, 92.5, 119.0]))
        self.assertEqual(out["status"], STATUS_STOP)
        self.assertAlmostEqual(out["pnl_pct"], -7.1, places=2)
        self.assertEqual(out["days_active"], 2)
        self.assertEqual(out["exit_date"], "2026-11-24")
        self.assertEqual(out["current_price"], 92.9, "the later rally must not reopen a stopped pick")

    def test_an_intraday_low_through_minus_ten_stops_at_the_line(self):
        bars = _bars([99.0, 96.0], opens=[99.0, 97.0], lows=[98.0, 89.0])
        out = replay_recommendation(REC_DATE, 100.0, bars)
        self.assertEqual(out["status"], STATUS_STOP)
        self.assertAlmostEqual(out["pnl_pct"], -10.0, places=2)
        self.assertEqual(out["current_price"], 90.0)
        self.assertIn("비상 손절", out["exit_advice"])

    def test_a_gap_below_the_emergency_line_fills_at_the_open(self):
        out = replay_recommendation(REC_DATE, 100.0, _bars([86.0], opens=[85.0], lows=[84.0]))
        self.assertEqual(out["status"], STATUS_STOP)
        self.assertAlmostEqual(out["pnl_pct"], -15.0, places=2)

    def test_after_an_18pct_peak_a_close_under_the_trailing_floor_takes_profit(self):
        # peak 121 -> floor = max(kijun 105, 121 - 3.0 * ATR 2) = 115
        bars = _bars([110.0, 120.0, 114.0], highs=[110.0, 121.0, 116.0], lows=[108.0, 117.0, 113.0], kijun=105.0, atr=2.0)
        out = replay_recommendation(REC_DATE, 100.0, bars)
        self.assertEqual(out["status"], STATUS_PROFIT)
        self.assertAlmostEqual(out["pnl_pct"], 14.0, places=2)
        self.assertAlmostEqual(out["max_gain_pct"], 21.0, places=2)
        self.assertEqual(out["exit_date"], "2026-11-25")

    def test_a_winner_above_its_floor_keeps_running(self):
        bars = _bars([110.0, 120.0, 118.0], highs=[110.0, 121.0, 119.0], kijun=105.0, atr=2.0)
        out = replay_recommendation(REC_DATE, 100.0, bars)
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertIn("트레일링 홀딩", out["exit_advice"])

    def test_a_close_under_the_kijun_alone_is_not_an_exit(self):
        # C-2: the standalone kijun exit is disabled; only the stops and the trailing floor close.
        out = replay_recommendation(REC_DATE, 100.0, _bars([97.0, 96.0], kijun=99.0, atr=2.0))
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertAlmostEqual(out["pnl_pct"], -4.0, places=2)

    def test_it_expires_after_the_session_horizon(self):
        self.assertEqual(TRACKING_MAX_SESSIONS, 65)
        out = replay_recommendation(REC_DATE, 100.0, _bars([101.0] * 6), max_sessions=5)
        self.assertEqual(out["status"], STATUS_EXPIRED)
        self.assertEqual(out["days_active"], 5)
        self.assertAlmostEqual(out["pnl_pct"], 1.0, places=2)
        still_open = replay_recommendation(REC_DATE, 100.0, _bars([101.0] * 4), max_sessions=5)
        self.assertEqual(still_open["status"], STATUS_OPEN)

    def test_a_trailing_winner_is_not_expired(self):
        out = replay_recommendation(REC_DATE, 100.0, _bars([120.0] * 6), max_sessions=5)
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertEqual(out["days_active"], 6)

    def test_nothing_to_say_before_a_session_has_followed(self):
        earlier = _bars([100.0, 60.0], first_day="2026-11-19")  # Thu, Fri before the recommendation
        self.assertIsNone(replay_recommendation(REC_DATE, 100.0, earlier))
        self.assertIsNone(replay_recommendation(REC_DATE, 100.0, None))
        self.assertIsNone(replay_recommendation(REC_DATE, 0.0, _bars([101.0])))

    def test_bars_before_the_recommendation_are_ignored(self):
        bars = _bars([100.0, 60.0, 101.0, 102.0], first_day="2026-11-19")
        out = replay_recommendation(REC_DATE, 100.0, bars)
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertEqual(out["days_active"], 2)
        self.assertAlmostEqual(out["pnl_pct"], 2.0, places=2)

    def test_a_split_after_the_recommendation_rescales_the_entry(self):
        bars = _bars([101.0, 102.0], splits=[2.0, 0.0])  # recorded at 200 before a 2-for-1
        out = replay_recommendation(REC_DATE, 200.0, bars)
        self.assertEqual(out["status"], STATUS_OPEN)
        self.assertAlmostEqual(out["pnl_pct"], 2.0, places=2)

    def test_timezone_aware_bars_are_read_by_their_market_day(self):
        bars = _bars([101.0, 102.0])
        bars.index = bars.index.tz_localize("America/New_York")
        out = replay_recommendation(REC_DATE, 100.0, bars)
        self.assertEqual(out["days_active"], 2)

    def test_replaying_again_gives_the_same_answer(self):
        bars = _bars([98.0, 92.9, 120.0], lows=[97.5, 92.5, 119.0])
        self.assertEqual(replay_recommendation(REC_DATE, 100.0, bars), replay_recommendation(REC_DATE, 100.0, bars))


class _TrackerDbMixin:
    def setUp(self):
        super().setUp()
        self._db_dir = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._db_dir.name, "track_record.db")
        persistence.init_database()

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._db_dir.cleanup()
        super().tearDown()

    def rows(self, ticker=None):
        with persistence.get_connection() as conn:
            found = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY date, id").fetchall()]
        return [r for r in found if ticker is None or r["ticker"] == ticker]

    def row(self, ticker):
        (only,) = self.rows(ticker)
        return only

    @staticmethod
    def source(frames):
        """A price source that serves `frames` by ticker and records what it was asked."""
        calls = []

        def fetch(ticker, start):
            calls.append((ticker, start))
            frame = frames.get(ticker)
            if isinstance(frame, Exception):
                raise frame
            return frame

        fetch.calls = calls
        return fetch


class TestEvaluateRecommendations(_TrackerDbMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        persistence.archive_daily_recommendations(
            REC_DATE, [{"ticker": "AAA", "price": 100.0}], [], [{"ticker": "BBB", "price": 50.0}]
        )

    def test_open_rows_are_replayed_as_longs_and_stored(self):
        fetch = self.source({
            "AAA": _bars([101.0, 102.0, 103.0, 104.0, 105.0]),
            "BBB": _bars([49.0, 46.0, 55.0], lows=[48.5, 45.5, 54.0]),
        })
        summary = tracker.evaluate_recommendations("2026-11-27", fetch_bars=fetch)
        self.assertEqual(summary, {"rows": 2, "updated": 2, "closed": 1, "waiting": 0, "no_data": 0})

        rising = self.row("AAA")
        self.assertEqual(rising["status"], STATUS_OPEN)
        self.assertAlmostEqual(rising["pnl_pct"], 5.0, places=2)
        self.assertEqual(rising["days_active"], 5)
        self.assertEqual(rising["current_price"], 105.0)
        self.assertEqual(rising["type"], "DUAL_5_STAR")

        falling = self.row("BBB")
        self.assertEqual(falling["status"], STATUS_STOP)
        self.assertAlmostEqual(falling["pnl_pct"], -8.0, places=2)
        self.assertEqual(falling["type"], "STRAT2_SNIPER")

    def test_history_is_requested_with_indicator_warmup(self):
        fetch = self.source({"AAA": _bars([101.0]), "BBB": _bars([50.5])})
        tracker.evaluate_recommendations("2026-11-27", fetch_bars=fetch)
        self.assertEqual(sorted(fetch.calls), [("AAA", "2026-08-25"), ("BBB", "2026-08-25")])

    def test_a_still_forming_bar_is_not_used(self):
        fetch = self.source({"AAA": _bars([101.0, 102.0, 60.0]), "BBB": _bars([50.5, 51.0, 20.0])})
        tracker.evaluate_recommendations("2026-11-24", fetch_bars=fetch)  # the third bar is 11-25
        self.assertEqual(self.row("AAA")["status"], STATUS_OPEN)
        self.assertAlmostEqual(self.row("AAA")["pnl_pct"], 2.0, places=2)
        self.assertEqual(self.row("BBB")["days_active"], 2)

    def test_rows_wait_until_a_session_has_followed(self):
        fetch = self.source({"AAA": _bars([99.0], first_day="2026-11-20"), "BBB": _bars([49.0], first_day="2026-11-20")})
        summary = tracker.evaluate_recommendations("2026-11-20", fetch_bars=fetch)
        self.assertEqual(summary["waiting"], 2)
        self.assertEqual(self.row("AAA")["pnl_pct"], 0.0)
        self.assertEqual(self.row("AAA")["exit_advice"], "신규 추천 진입 (DUAL_5_STAR)")

    def test_one_ticker_failing_leaves_its_rows_and_not_the_others(self):
        fetch = self.source({"AAA": RuntimeError("yahoo down"), "BBB": _bars([49.0, 46.0], lows=[48.5, 45.5])})
        summary = tracker.evaluate_recommendations("2026-11-27", fetch_bars=fetch)
        self.assertEqual(summary["no_data"], 1)
        self.assertEqual(summary["updated"], 1)
        self.assertEqual(self.row("AAA")["pnl_pct"], 0.0)
        self.assertEqual(self.row("BBB")["status"], STATUS_STOP)

    def test_closed_rows_stay_closed_daily_and_are_rebuilt_on_request(self):
        # What the old short-side formula left behind: a riser stored as a stop.
        with persistence.get_connection() as conn:
            conn.execute("UPDATE trades SET status = 'CLOSED_STOP', pnl_pct = -7.82 WHERE ticker = 'AAA'")
            conn.commit()
        fetch = self.source({"AAA": _bars([104.0, 107.82]), "BBB": _bars([50.5, 51.0])})

        tracker.evaluate_recommendations("2026-11-27", fetch_bars=fetch)
        self.assertEqual(self.row("AAA")["status"], "CLOSED_STOP", "a daily run only touches open rows")

        summary = tracker.evaluate_recommendations("2026-11-27", only_open=False, fetch_bars=fetch)
        self.assertEqual(summary["rows"], 2)
        rebuilt = self.row("AAA")
        self.assertEqual(rebuilt["status"], STATUS_OPEN)
        self.assertAlmostEqual(rebuilt["pnl_pct"], 7.82, places=2)

    def test_legacy_short_rows_are_left_alone(self):
        with persistence.get_connection() as conn:
            conn.execute("UPDATE trades SET type = 'BEAR' WHERE ticker = 'BBB'")
            conn.commit()
        fetch = self.source({"AAA": _bars([101.0]), "BBB": _bars([40.0])})
        summary = tracker.evaluate_recommendations("2026-11-27", fetch_bars=fetch)
        self.assertEqual(summary["rows"], 1)
        self.assertEqual(self.row("BBB")["pnl_pct"], 0.0)
        self.assertEqual([c[0] for c in fetch.calls], ["AAA"])


class TestRecordConfirmedSession(_TrackerDbMixin, unittest.TestCase):
    FEED = {
        "signal_session_date": "2026-11-25",
        "tier1": [{"ticker": "AAA", "price": 100.0, "target_price": 118.0, "stop_price": 93.0}],
        "tier2": [],
        "tier3": [{"ticker": "BBB", "price": 50.0}, {"ticker": "NOPRICE", "price": None}, {"price": 9.0}],
        "macro": {
            "macro_climate": {"macro_stance": "CASH_EXIT", "msi_score": 85.9, "external_shocks": ["oil"]},
            "macro_gauges": {"vix": {"val": 18.4, "status": "NORMAL"}},
        },
    }

    def test_the_feed_picks_are_archived_under_the_entry_session(self):
        summary = tracker.record_confirmed_session(self.FEED, "2026-11-27", "2026-11-25", fetch_bars=self.source({}))
        self.assertEqual(summary["archived"], 2, "picks without a ticker or a price are dropped, not fatal")
        self.assertFalse(summary["already_recorded"])

        stored = {r["ticker"]: r for r in self.rows()}
        self.assertEqual(set(stored), {"AAA", "BBB"})
        self.assertEqual(stored["AAA"]["date"], "2026-11-27")
        self.assertEqual(stored["AAA"]["type"], "DUAL_5_STAR")
        self.assertEqual(stored["AAA"]["entry_price"], 100.0)
        self.assertEqual(stored["BBB"]["type"], "STRAT2_SNIPER")
        self.assertTrue(tracker.session_recorded("2026-11-27"))

        history = persistence.get_daily_recommendation_history()
        self.assertEqual(history[0]["date"], "2026-11-27")
        self.assertEqual(history[0]["macro_stance"], "CASH_EXIT (85.9pt)")

    def test_a_session_is_archived_once_and_tracked_rows_are_not_reset(self):
        tracker.record_confirmed_session(self.FEED, "2026-11-27", "2026-11-25", fetch_bars=self.source({}))
        later = self.source({"AAA": _bars([103.0], first_day="2026-11-27"), "BBB": _bars([51.0], first_day="2026-11-27")})
        tracker.evaluate_recommendations("2026-11-27", fetch_bars=later)
        self.assertAlmostEqual(self.row("AAA")["pnl_pct"], 3.0, places=2)

        again = tracker.record_confirmed_session(self.FEED, "2026-11-27", "2026-11-25", fetch_bars=self.source({}))
        self.assertTrue(again["already_recorded"])
        self.assertEqual(again["archived"], 0)
        self.assertEqual(len(self.rows()), 2)
        self.assertAlmostEqual(self.row("AAA")["pnl_pct"], 3.0, places=2, msg="a second archive would reset it to 0")

    def test_earlier_picks_are_repriced_through_the_signal_session(self):
        persistence.archive_daily_recommendations("2026-11-24", [{"ticker": "OLD", "price": 10.0}], [], [])
        fetch = self.source({"OLD": _bars([10.5, 11.0, 5.0], first_day="2026-11-24")})
        summary = tracker.record_confirmed_session(self.FEED, "2026-11-27", "2026-11-25", fetch_bars=fetch)
        self.assertEqual(summary["evaluation"]["updated"], 1)
        self.assertAlmostEqual(self.row("OLD")["pnl_pct"], 10.0, places=2, msg="11-26 is past the signal session")

    def test_a_session_without_picks_is_still_recorded_once(self):
        feed = {"tier1": [], "tier2": [], "tier3": [], "macro": {}}
        first = tracker.record_confirmed_session(feed, "2026-11-27", "2026-11-25", fetch_bars=self.source({}))
        self.assertEqual(first["archived"], 0)
        self.assertTrue(tracker.session_recorded("2026-11-27"))
        second = tracker.record_confirmed_session(feed, "2026-11-27", "2026-11-25", fetch_bars=self.source({}))
        self.assertTrue(second["already_recorded"])


class TestKeeperRecordsEachSessionOnce(_FeedDirMixin, unittest.IsolatedAsyncioTestCase):
    def _keeper(self, recorder, scan=None):
        return ConfirmedEodFeedKeeper(
            run_scan=scan or AsyncMock(return_value=True), feed_path=self.feed_path, record_session=recorder
        )

    async def test_a_fresh_feed_is_recorded_once_per_session(self):
        self.write_feed("2026-11-25")
        recorder = AsyncMock(return_value={"archived": 3})
        keeper = self._keeper(recorder)

        res = await keeper.tick(now=_et(2026, 11, 26, 12, 0), now_ts=1000.0)
        self.assertEqual(res["action"], "NONE")
        recorder.assert_awaited_once()
        status, feed_path = recorder.await_args.args
        self.assertEqual(status["entry_session_date"], "2026-11-27")
        self.assertEqual(status["need_signal_date"], "2026-11-25")
        self.assertEqual(feed_path, self.feed_path)

        await keeper.tick(now=_et(2026, 11, 26, 12, 5), now_ts=1300.0)
        await keeper.tick(now=_et(2026, 11, 27, 9, 35), now_ts=9000.0)   # same entry session, market open
        recorder.assert_awaited_once()

        # Black Friday closes at 13:00 ET; once it settles the next entry is Monday 11-30.
        self.write_feed("2026-11-27")
        await keeper.tick(now=_et(2026, 11, 27, 14, 30), now_ts=20000.0)
        self.assertEqual(recorder.await_count, 2)
        self.assertEqual(recorder.await_args.args[0]["entry_session_date"], "2026-11-30")

    async def test_a_feed_the_keeper_just_rebuilt_is_recorded(self):
        self.write_feed("2026-11-24")

        async def scan():
            self.write_feed("2026-11-25")
            return True

        recorder = AsyncMock(return_value={})
        res = await self._keeper(recorder, AsyncMock(side_effect=scan)).tick(now=_et(2026, 11, 26, 9, 0), now_ts=1000.0)
        self.assertEqual(res["action"], "REFRESHED")
        recorder.assert_awaited_once()

    async def test_an_unconfirmed_feed_is_never_recorded(self):
        self.write_feed("2026-11-24")
        recorder = AsyncMock(return_value={})
        keeper = self._keeper(recorder, AsyncMock(return_value=True))    # the rebuild does not confirm 11-25
        res = await keeper.tick(now=_et(2026, 11, 26, 9, 0), now_ts=1000.0)
        self.assertEqual(res["action"], "REFRESH_NOT_CONFIRMED")
        # Black Friday's regular session: the 11-24 feed is stale and cannot be rebuilt yet.
        waiting = await self._keeper(recorder).tick(now=_et(2026, 11, 27, 10, 30), now_ts=1000.0)
        self.assertEqual(waiting["action"], "WAIT_FOR_CLOSED_MARKET")
        recorder.assert_not_awaited()

    async def test_a_failing_record_never_disturbs_the_keeper_and_stops_retrying(self):
        self.write_feed("2026-11-25")
        recorder = AsyncMock(side_effect=RuntimeError("yahoo down"))
        keeper = self._keeper(recorder)
        with mock.patch.object(sys, "stderr"):
            for i in range(keeper_mod.RECORD_MAX_ATTEMPTS + 3):
                res = await keeper.tick(now=_et(2026, 11, 26, 12, 0), now_ts=1000.0 + 300 * i)
                self.assertEqual(res["action"], "NONE")
                self.assertTrue(res["fresh"])
        self.assertEqual(recorder.await_count, keeper_mod.RECORD_MAX_ATTEMPTS)

    async def test_a_record_that_recovers_is_not_repeated(self):
        self.write_feed("2026-11-25")
        recorder = AsyncMock(side_effect=[RuntimeError("yahoo down"), {"archived": 1}])
        keeper = self._keeper(recorder)
        with mock.patch.object(sys, "stderr"):
            for i in range(4):
                await keeper.tick(now=_et(2026, 11, 26, 12, 0), now_ts=1000.0 + 300 * i)
        self.assertEqual(recorder.await_count, 2)

    def test_only_the_server_keeper_records(self):
        self.assertIs(keeper_mod.default_eod_feed_keeper._record_session, keeper_mod.record_recommendations)
        self.assertIsNone(ConfirmedEodFeedKeeper(feed_path=self.feed_path)._record_session)

    def test_the_confirmed_feed_file_is_handed_to_the_tracker(self):
        self.write_feed("2026-11-25")
        status = {"entry_session_date": "2026-11-27", "need_signal_date": "2026-11-25"}
        with mock.patch.object(tracker, "record_confirmed_session", return_value={"archived": 1}) as record:
            self.assertEqual(keeper_mod.record_confirmed_feed(status, self.feed_path), {"archived": 1})
        with open(self.feed_path, encoding="utf-8") as fh:
            record.assert_called_once_with(json.load(fh), "2026-11-27", "2026-11-25")

        with self.assertRaises(RuntimeError):
            keeper_mod.record_confirmed_feed(status, os.path.join(self._tmp.name, "missing.json"))


class TestBotTrackRecord(unittest.TestCase):
    @staticmethod
    def _history(pnls, rec_type="DUAL_5_STAR", status="CLOSED_STOP"):
        return pd.DataFrame({"type": rec_type, "status": status, "pnl_pct": pnls})

    def test_health_counts_the_archived_recommendation_types(self):
        # Only rows typed 'BULL' used to count, and the archive never leaves one behind.
        verdict = bot._tracking_health(self._history([5.0, 3.0, 1.0, -7.1]))
        self.assertEqual(verdict, "검증 정상 가동 (실전 누적 승률: 75.0%)")
        self.assertIn("재점검", bot._tracking_health(self._history([5.0, -7.1, -7.4, -8.0], rec_type="STRAT2_SNIPER")))

    def test_health_waits_for_enough_closed_recommendations(self):
        self.assertIn("누적 단계", bot._tracking_health(self._history([5.0, 3.0, 1.0])))
        self.assertIn("누적 단계", bot._tracking_health(self._history([5.0] * 6, status="OPEN")))
        self.assertIn("누적 단계", bot._tracking_health(pd.DataFrame(columns=bot.TRADE_COLUMNS)))

    def _run(self, status):
        with mock.patch.object(bot.eod_feed_keeper, "confirmed_feed_status", return_value=status), \
             mock.patch.object(bot.eod_feed_keeper, "record_confirmed_feed") as record, \
             mock.patch.object(bot.recommendation_tracker, "evaluate_recommendations") as evaluate, \
             mock.patch.object(bot, "_load_trade_history", return_value=self._history([5.0, 3.0, 1.0, -7.1])):
            verdict = bot.update_recommendation_track_record()
        return verdict, record, evaluate

    def test_a_current_confirmed_feed_is_recorded(self):
        status = {"fresh": True, "need_signal_date": "2026-11-25", "entry_session_date": "2026-11-27"}
        verdict, record, evaluate = self._run(status)
        record.assert_called_once_with(status)
        evaluate.assert_not_called()
        self.assertIn("75.0%", verdict)

    def test_without_a_confirmed_feed_open_picks_are_only_repriced(self):
        status = {"fresh": False, "need_signal_date": "2026-11-25", "entry_session_date": "2026-11-27"}
        verdict, record, evaluate = self._run(status)
        record.assert_not_called()
        evaluate.assert_called_once_with("2026-11-25")
        self.assertIn("75.0%", verdict)

    def test_a_tracker_failure_still_yields_a_briefing_verdict(self):
        with mock.patch.object(bot.eod_feed_keeper, "confirmed_feed_status", side_effect=RuntimeError("boom")), \
             mock.patch.object(bot, "_load_trade_history", return_value=pd.DataFrame(columns=bot.TRADE_COLUMNS)), \
             mock.patch("builtins.print"):
            self.assertIn("누적 단계", bot.update_recommendation_track_record())


if __name__ == "__main__":
    unittest.main()
