"""
Regression tests for five defects found while refactoring (2026-12-07):

1. The daily briefing looked for a nested "conviction" block that the feed never
   writes, so it never showed the real conviction picks or the Top-5 rank matrix.
2. Briefing labels still said +15% / -5% / "약 33%" while the prices next to them
   were computed from the C-2 constants (+18% / -7%, regime slot weights).
3. The feed's VIX lookup carried a dead branch that read a key ("gauges") the feed
   never has. Had the key been right it would have fed placeholder gauge values into
   the leverage decision, so the branch is gone and VIX always comes from Yahoo.
4. The chart API answered 404 when a stored chart was one session behind and the
   recompute failed, instead of serving the stored chart.
5. The stream scanner's reason lists were an arbitrary four members of a set.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import al_sangmoo_daily_bot as bot
import generate_dashboard_feed as gdf
import youtube_stream_scanner as yss
from al_sangmoo.core.constants import (
    EMERGENCY_STOP_PCT,
    EOD_HARD_STOP_PCT,
    HARD_STOP_PCT,
    SLOT_WEIGHTS_BEAR,
    SLOT_WEIGHTS_BULL,
    TRAILING_ACTIVATE_PCT,
)
from al_sangmoo.infrastructure.brokers import kis_broker
from al_sangmoo.interfaces.api.routers import charts


def _pick(ticker, rank, slot_weight=0.25):
    return {
        "ticker": ticker, "name": f"{ticker} Corp", "sector": "TEST", "conviction_rank": rank,
        "conviction_score": 90.0 - rank, "rs_3m": 5.0, "price": 100.0,
        "target_price": 118.0, "stop_price": 93.0, "obv_status": "BULL_FLOW",
        "sizing": {"shares": 3, "allocated_usd": 300.0, "slot_weight": slot_weight},
        "rationale": f"rationale for {ticker}",
    }


def _feed(is_bull=False, **extra):
    feed = {"macro": {"is_bull_regime": is_bull, "msi_score": 40.0}, "portfolio": {"holdings": []}}
    feed.update(extra)
    return feed


TIER1 = [{"ticker": "TIERA", "price": 50.0}, {"ticker": "TIERB", "price": 60.0}]


def _html(feed, tier1=TIER1):
    return bot.render_briefing_html("2026-12-07", list(tier1), [], [], [], "HEALTH", {}, feed)


class TestBriefingShowsFeedConvictionPicks(unittest.TestCase):
    def test_reads_the_keys_the_feed_publishes(self):
        html = _html(_feed(
            top_conviction_pick=_pick("CONVA", 1),
            top_conviction_runner_up=_pick("CONVB", 2),
            ranked_conviction_list=[_pick("CONVA", 1), _pick("CONVB", 2), _pick("CONVC", 3)],
        ))
        self.assertIn("CONVA", html)
        self.assertIn("CONVB", html)
        self.assertIn("rationale for CONVA", html)
        self.assertIn("TOP 5 RANK MATRIX", html)
        self.assertIn("CONVC", html)
        self.assertNotIn("TIERA", html, "Tier-1 stand-ins must not replace a real conviction pick")

    def test_nested_conviction_block_is_still_read(self):
        html = _html(_feed(conviction={"top_pick": _pick("NESTA", 1), "ranked_candidates": [_pick("NESTA", 1)]}))
        self.assertIn("NESTA", html)
        self.assertIn("TOP 5 RANK MATRIX", html)

    def test_tier1_stands_in_only_without_conviction_picks(self):
        html = _html(_feed())
        self.assertIn("TIERA", html)
        self.assertIn("TIERB", html)
        self.assertNotIn("TOP 5 RANK MATRIX", html)

    def test_markdown_briefing_lists_the_feed_picks(self):
        feed = _feed(top_conviction_pick=_pick("CONVA", 1), top_conviction_runner_up=_pick("CONVB", 2))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bot.print_markdown_briefing("2026-12-07", list(TIER1), [], [], [], "HEALTH", {}, feed)
        out = buf.getvalue()
        self.assertIn("#1 Top Pick: CONVA", out)
        self.assertIn("#2 Runner Up: CONVB", out)


class TestBriefingLabelsFollowC2Constants(unittest.TestCase):
    def test_target_and_stop_labels_match_the_constants(self):
        html = _html(_feed(top_conviction_pick=_pick("CONVA", 1)))
        self.assertIn(f"목표가(+{TRAILING_ACTIVATE_PCT:.0f}%)", html)
        self.assertIn(f"손절선(-{HARD_STOP_PCT:.0f}%)", html)
        self.assertIn(f"종가 손절(-{EOD_HARD_STOP_PCT:.0f}%)", html)
        self.assertIn(f"장중 비상 손절(-{EMERGENCY_STOP_PCT:.0f}%)", html)
        for stale in ("+15%", "(-5%)", "약 33%", "1,000만원 기준"):
            self.assertNotIn(stale, html)

    def test_slot_weight_comes_from_the_pick_sizing(self):
        html = _html(_feed(top_conviction_pick=_pick("CONVA", 1, slot_weight=0.25)))
        self.assertIn("슬롯 목표 비중 25%", html)

    def test_slot_weight_falls_back_to_the_regime_table(self):
        sizing = {}
        self.assertAlmostEqual(bot._slot_weight_pct(sizing, bot.TOP_PICK_CARD, True), SLOT_WEIGHTS_BULL[0] * 100)
        self.assertAlmostEqual(bot._slot_weight_pct(sizing, bot.RUNNER_UP_CARD, True), SLOT_WEIGHTS_BULL[1] * 100)
        self.assertAlmostEqual(bot._slot_weight_pct(sizing, bot.TOP_PICK_CARD, False), SLOT_WEIGHTS_BEAR[0] * 100)


class TestLeverageVixComesStraightFromYahoo(unittest.TestCase):
    """The leverage overlay (VIX < 20 allows 1.5x) must never be decided on a display gauge."""

    def test_returns_the_latest_yahoo_close(self):
        ticker = mock.Mock()
        ticker.history.return_value = pd.DataFrame({"Close": [30.5, 31.5]})
        yahoo = mock.Mock(return_value=ticker)
        with mock.patch.object(gdf.yf, "Ticker", yahoo):
            self.assertEqual(gdf._fetch_vix_close(), 31.5)
        yahoo.assert_called_once_with("^VIX")

    def test_unreadable_vix_is_none_so_leverage_stays_off(self):
        from al_sangmoo.domain.risk.macro_guardrail import evaluate_dynamic_leverage

        with mock.patch.object(gdf.yf, "Ticker", mock.Mock(side_effect=RuntimeError("yahoo down"))):
            self.assertIsNone(gdf._fetch_vix_close())
        empty = mock.Mock()
        empty.history.return_value = pd.DataFrame()
        with mock.patch.object(gdf.yf, "Ticker", mock.Mock(return_value=empty)):
            self.assertIsNone(gdf._fetch_vix_close())
        self.assertFalse(evaluate_dynamic_leverage(spy_close=700.0, spy_sma200=600.0, vix=None)["leverage_mode"])

    def test_feed_build_does_not_take_vix_from_the_gauges(self):
        with open(os.path.join(PROJECT_ROOT, "generate_dashboard_feed.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("vix=_fetch_vix_close()", src)
        self.assertNotIn('get("gauges")', src)


class TestStoredChartServedWhenRecomputeFails(unittest.IsolatedAsyncioTestCase):
    SESSION = "2026-12-07"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        charts.CHART_CACHE.clear()
        self.addCleanup(charts.CHART_CACHE.clear)
        self.compute = mock.Mock(return_value=None)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(charts, "CHARTS_DIR", self._tmp.name))
        stack.enter_context(mock.patch.object(charts, "compute_all_indicators", self.compute))
        stack.enter_context(mock.patch.object(charts, "get_market_session_date", return_value=self.SESSION))
        stack.enter_context(mock.patch.object(kis_broker.default_kis_broker, "get_daily_ohlcv", return_value=None))
        stack.enter_context(mock.patch.object(kis_broker.default_kis_broker, "get_realtime_candle", return_value=None))
        stack.enter_context(mock.patch("al_sangmoo.infrastructure.persistence.get_live_portfolio", return_value={"holdings": []}))

    def _store(self, ticker, bars, last_date="2026-11-20", name=None):
        days = pd.bdate_range(end=last_date, periods=bars)
        candles = [{"time": d.strftime("%Y-%m-%d"), "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5} for d in days]
        with open(os.path.join(self._tmp.name, f"{name or ticker}.json"), "w", encoding="utf-8") as fh:
            json.dump({"ticker": ticker, "candles": candles, "marker": "stored"}, fh)

    async def test_stale_file_is_served_when_both_sources_fail(self):
        self._store("NVDA", charts.MIN_DAILY_BARS + 10)
        data = await charts.get_chart_data("NVDA")
        self.assertEqual(data["marker"], "stored")
        self.assertEqual(data["candles"][-1]["time"], "2026-11-20")
        self.compute.assert_called()          # the stale file did trigger a recompute first

    async def test_fresh_compute_still_wins_over_the_stale_file(self):
        self._store("NVDA", charts.MIN_DAILY_BARS + 10)
        days = pd.bdate_range(end="2026-12-04", periods=charts.MIN_DAILY_BARS + 20)
        fresh = {"ticker": "NVDA", "marker": "fresh",
                 "candles": [{"time": d.strftime("%Y-%m-%d"), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0} for d in days]}
        self.compute.return_value = fresh
        data = await charts.get_chart_data("NVDA")
        self.assertEqual(data["marker"], "fresh")

    async def test_no_usable_file_is_still_a_404(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            await charts.get_chart_data("NVDA")
        self.assertEqual(ctx.exception.status_code, 404)

        self._store("NVDA", 40)                               # too short to chart
        with self.assertRaises(HTTPException):
            await charts.get_chart_data("NVDA")

        self._store("AMD", charts.MIN_DAILY_BARS + 10, name="NVDA")   # another ticker's payload
        with self.assertRaises(HTTPException):
            await charts.get_chart_data("NVDA")


class TestStreamReasonsAreDeterministic(unittest.TestCase):
    def _transcript(self, keywords):
        words = []
        for word in keywords:
            if len(" ".join(words + [word])) > yss.MENTION_CONTEXT_CHARS - 10:
                break
            words.append(word)
        self.assertGreaterEqual(len(words), 5, "need more than four keywords inside the mention window")
        # Written in reverse so the result cannot simply mirror the order of appearance.
        return "알파기업 " + " ".join(reversed(words)), words

    def test_reasons_follow_the_keyword_table_order(self):
        text, _ = self._transcript(yss.POS_KEYWORDS)
        result = yss._analyze_ticker_mentions("ALPH", ["알파기업"], text)
        expected = [w for w in yss.POS_KEYWORDS if w in text][:4]
        self.assertEqual(result["positive_reasons"], expected)
        self.assertEqual(len(result["positive_reasons"]), 4)

    def test_caution_reasons_follow_the_keyword_table_order(self):
        text, _ = self._transcript(yss.NEG_KEYWORDS)
        result = yss._analyze_ticker_mentions("ALPH", ["알파기업"], text)
        self.assertEqual(result["caution_reasons"], [w for w in yss.NEG_KEYWORDS if w in text][:4])


if __name__ == "__main__":
    unittest.main()
