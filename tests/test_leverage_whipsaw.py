"""
Regression for the QLD whipsaw (2026-10-23: ~25 QLD <-> QQQ round trips as VIX hovered
around 20; 10/30-11/03: a buy-at-open / sell-in-the-afternoon round trip a day) and the
2026-11-05 QLD oversizing (25 -> 47 shares on phantom paper cash).
The overlay is decided once per US session: SPY vs SMA200 from the prior close, VIX from
the session's opening print (prior close only if the open never prints). Intraday moves
cannot flip it, a missing input keeps the last mode, both daemons share the decision, it
survives a server restart, and proxy sizing uses the equity seen at the session's start.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.domain.risk.cash_proxy import (
    build_cash_proxy_plan,
    current_leverage_mode,
    prior_close_leverage_inputs,
    reset_leverage_latch,
    resolve_session_leverage_mode,
    session_sizing_equity,
)

SPY_BULL = {"spy_close": 760.0, "spy_sma200": 726.0}
ET = ZoneInfo("America/New_York")


def _et(m, d, h, mi):
    return datetime(2026, m, d, h, mi, tzinfo=ET)


def _spy_regime(dates, close=760.0, sma200=726.0):
    return {**SPY_BULL, "spy_history": [{"date": d, "close": close, "sma200": sma200} for d in dates]}


class _VixHistory:
    """Stands in for yf.Ticker('^VIX'): daily closes and opening prints keyed by ISO date."""

    def __init__(self, closes, opens=None):
        import pandas as pd
        self._daily = pd.DataFrame(
            {"Close": list(closes.values())},
            index=pd.DatetimeIndex([pd.Timestamp(d) for d in closes]),
        )
        opens = opens or {}
        self._intraday = pd.DataFrame(
            {"Open": list(opens.values()), "Close": [v + 1.0 for v in opens.values()]},
            index=pd.DatetimeIndex([pd.Timestamp(f"{d} 09:31", tz=ET) for d in opens], tz=ET),
        )

    def history(self, period="1mo", interval="1d"):
        return self._intraday if interval == "1m" else self._daily


def _deleverage_reason(session):
    from al_sangmoo.infrastructure.persistence import get_connection
    with get_connection() as conn:
        row = conn.execute(
            "SELECT reason FROM leverage_deleverage_sessions WHERE session_date = ?", (session,)
        ).fetchone()
    return row[0] if row else None


class _IsolatedLatchMixin:
    """Each test gets its own DB: persisted leverage state must not leak between tests."""

    def setUp(self):
        import db_manager
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmpdir.name, "test_leverage_latch.db")
        db_manager.init_database()
        reset_leverage_latch()

    def tearDown(self):
        reset_leverage_latch()
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()


class TestOncePerSessionDecision(_IsolatedLatchMixin, unittest.TestCase):

    def _modes(self, vix_series, session="2026-10-23"):
        return [
            resolve_session_leverage_mode(SPY_BULL["spy_close"], SPY_BULL["spy_sma200"], v, session)
            for v in vix_series
        ]

    def test_first_decision_holds_for_the_whole_session(self):
        self.assertEqual(self._modes([19.9, 20.1, 19.9, 23.9, 19.8]), [True] * 5)
        reset_leverage_latch()
        self.assertEqual(self._modes([20.1, 19.0, 15.0], session="2026-10-26"), [False] * 3)

    def test_next_session_decides_again(self):
        self.assertEqual(self._modes([21.0], session="2026-10-23"), [False])
        self.assertEqual(self._modes([19.0], session="2026-10-26"), [True])
        self.assertEqual(self._modes([20.5], session="2026-10-27"), [False])

    def test_missing_input_keeps_mode_and_decides_later(self):
        self.assertEqual(self._modes([19.0], session="2026-10-23"), [True])
        self.assertEqual(self._modes([None, None, 25.0], session="2026-10-26"), [True, True, False])

    def test_no_history_and_no_data_stays_at_1x(self):
        self.assertEqual(self._modes([None]), [False])

    def test_bear_regime_never_levers(self):
        self.assertFalse(resolve_session_leverage_mode(700.0, 726.0, 12.0, "2026-10-23"))

    def test_intraday_vix_swings_trade_qld_at_most_once(self):
        """Replays an oscillating session through the sleeve planner and counts QLD orders."""
        qld_qty = 0
        qld_orders = 0
        for vix in [19.9, 20.1, 19.9, 20.05, 19.8, 20.2, 19.9, 19.85]:
            lev = resolve_session_leverage_mode(760.0, 726.0, vix, "2026-10-23")
            holdings = [{"ticker": "QQQ", "quantity": 3.0, "current_price": 700.0}]
            if qld_qty:
                holdings.append({"ticker": "QLD", "quantity": float(qld_qty), "current_price": 86.0})
            plan = build_cash_proxy_plan(
                total_equity_usd=7500.0, holdings=holdings, cash_usd=7500.0 - 2100.0 - qld_qty * 86.0,
                leverage_mode=lev, qqq_price=700.0, qld_price=86.0, is_bull=True, max_slots=3,
            )
            for act in plan.get("actions") or []:
                if act.get("ticker") == "QLD":
                    qld_orders += 1
                    qty = int(act.get("qty") or 0)
                    qld_qty = qld_qty + qty if act.get("side") == "BUY" else max(0, qld_qty - qty)
        self.assertLessEqual(qld_orders, 1, "the session's boost is the only QLD order")


class TestPriorCloseInputs(_IsolatedLatchMixin, unittest.TestCase):

    def test_uses_previous_session_row_not_todays_partial_bar(self):
        regime = {"spy_history": [
            {"date": "2026-10-30", "close": 750.0, "sma200": 720.0},
            {"date": "2026-11-02", "close": 755.0, "sma200": 721.0},
            {"date": "2026-11-03", "close": 700.0, "sma200": 722.0},  # today's live bar
        ]}
        vix = _VixHistory({"2026-10-30": 19.42, "2026-11-02": 21.15, "2026-11-03": 18.0})
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime), \
             patch("yfinance.Ticker", return_value=vix):
            self.assertEqual(prior_close_leverage_inputs("2026-11-03"), (755.0, 721.0, 21.15, "2026-11-02"))

    def test_reference_day_skips_holidays(self):
        regime = _spy_regime(["2026-11-24", "2026-11-25"])
        vix = _VixHistory({"2026-11-24": 16.0, "2026-11-25": 17.5})
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime), \
             patch("yfinance.Ticker", return_value=vix):
            _, _, v, ref = prior_close_leverage_inputs("2026-11-27")
        self.assertEqual((ref, v), ("2026-11-25", 17.5), "Thanksgiving (11/26) is not a reference day")


class TestOpeningVixDecision(_IsolatedLatchMixin, unittest.TestCase):

    def test_uses_opening_print_not_prior_close(self):
        """11/05: prior close 16.61 would lever up; a 21.5 open keeps the session at 1.0x."""
        regime = _spy_regime(["2026-11-04"])
        vix = _VixHistory({"2026-11-04": 16.61}, opens={"2026-11-05": 21.5})
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime), \
             patch("yfinance.Ticker", return_value=vix):
            self.assertFalse(current_leverage_mode(_et(11, 5, 9, 32)))
        self.assertIn("open VIX=21.5", _deleverage_reason("2026-11-05"))

    def test_holds_last_mode_until_the_open_prints(self):
        regime = _spy_regime(["2026-11-04"])
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime):
            with patch("yfinance.Ticker", return_value=_VixHistory({"2026-11-04": 16.61})):
                self.assertFalse(current_leverage_mode(_et(11, 5, 9, 30)), "no print, no history: hold 1.0x")
            self.assertIsNone(_deleverage_reason("2026-11-05"), "nothing decided before the print")
            with patch("yfinance.Ticker", return_value=_VixHistory({}, opens={"2026-11-05": 17.1})):
                self.assertTrue(current_leverage_mode(_et(11, 5, 9, 32)))
            with patch("yfinance.Ticker", return_value=_VixHistory({}, opens={"2026-11-05": 30.0})):
                self.assertTrue(current_leverage_mode(_et(11, 5, 14, 0)), "decided once for the session")

    def test_falls_back_to_prior_close_when_open_never_prints(self):
        regime = _spy_regime(["2026-11-04"])
        vix = _VixHistory({"2026-11-04": 21.0})
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime), \
             patch("yfinance.Ticker", return_value=vix):
            self.assertFalse(current_leverage_mode(_et(11, 5, 9, 46)))
        self.assertIn("prior-close", _deleverage_reason("2026-11-05"))

    def test_replay_one_flip_per_regime_change(self):
        regime = _spy_regime(["2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03"])
        vix = _VixHistory(
            {"2026-10-29": 17.20, "2026-10-30": 19.42, "2026-11-02": 21.15, "2026-11-03": 20.83},
            opens={"2026-10-30": 18.1, "2026-11-02": 20.4, "2026-11-03": 21.0},
        )
        checks = [_et(m, d, h, mi)
                  for (m, d) in [(10, 30), (11, 2), (11, 3)]
                  for (h, mi) in [(9, 32), (11, 0), (14, 0), (15, 55)]]
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=regime), \
             patch("yfinance.Ticker", return_value=vix):
            modes = [current_leverage_mode(t) for t in checks]
        self.assertEqual(modes, [True] * 4 + [False] * 8)
        self.assertEqual(sum(1 for a, b in zip(modes, modes[1:]) if a != b), 1)


class TestSessionSizingEquity(_IsolatedLatchMixin, unittest.TestCase):

    def test_first_equity_of_the_session_is_kept(self):
        self.assertEqual(session_sizing_equity(4216.24, _et(11, 5, 9, 30)), 4216.24)
        self.assertEqual(session_sizing_equity(6150.0, _et(11, 5, 9, 31)), 4216.24)
        reset_leverage_latch()  # server restart
        self.assertEqual(session_sizing_equity(7501.44, _et(11, 5, 10, 0)), 4216.24)
        self.assertEqual(session_sizing_equity(5400.0, _et(11, 6, 9, 30)), 5400.0, "next session re-anchors")

    def test_phantom_cash_cannot_chain_qld_top_ups(self):
        """Replays 2026-11-05: every buy left its cost in paper cash, inflating equity."""
        qqq_px, qld_px = 684.0, 80.2
        qqq, qld, real_cash, phantom = 6, 0, 35.08, 0.0
        for minute in range(30, 40):
            holdings = [{"ticker": "QQQ", "quantity": float(qqq), "current_price": qqq_px}]
            if qld:
                holdings.append({"ticker": "QLD", "quantity": float(qld), "current_price": qld_px})
            cash = real_cash + phantom
            equity = qqq * qqq_px + qld * qld_px + cash
            plan = build_cash_proxy_plan(
                total_equity_usd=session_sizing_equity(equity, _et(11, 5, 9, minute)),
                holdings=holdings, cash_usd=cash, leverage_mode=True,
                qqq_price=qqq_px, qld_price=qld_px, is_bull=True, max_slots=3,
            )
            for act in plan.get("actions") or []:
                qty = int(act["qty"])
                notional = qty * (qqq_px if act["ticker"] == "QQQ" else qld_px)
                sign = 1 if act["side"] == "BUY" else -1
                if act["ticker"] == "QQQ":
                    qqq += sign * qty
                else:
                    qld += sign * qty
                real_cash -= sign * notional
                if act["side"] == "BUY":
                    phantom += notional  # paper still reports the spent cash
        self.assertEqual(qqq, 3)
        self.assertLessEqual(qld, 26, "QLD stays at the session-start 1.5x target")
        self.assertGreater(real_cash, -100.0, "no meaningful overspend")

    def test_without_anchor_the_replay_overbuys(self):
        """Guards the replay itself: unanchored sizing reproduces the 11/05 oversizing."""
        with patch("al_sangmoo.domain.risk.cash_proxy.session_sizing_equity", side_effect=lambda e, now=None: e):
            from al_sangmoo.domain.risk import cash_proxy
            qqq_px, qld_px = 684.0, 80.2
            qqq, qld, real_cash, phantom = 6, 0, 35.08, 0.0
            for _ in range(10):
                holdings = [{"ticker": "QQQ", "quantity": float(qqq), "current_price": qqq_px}]
                if qld:
                    holdings.append({"ticker": "QLD", "quantity": float(qld), "current_price": qld_px})
                cash = real_cash + phantom
                equity = qqq * qqq_px + qld * qld_px + cash
                plan = build_cash_proxy_plan(
                    total_equity_usd=cash_proxy.session_sizing_equity(equity),
                    holdings=holdings, cash_usd=cash, leverage_mode=True,
                    qqq_price=qqq_px, qld_price=qld_px, is_bull=True, max_slots=3,
                )
                for act in plan.get("actions") or []:
                    qty = int(act["qty"])
                    notional = qty * (qqq_px if act["ticker"] == "QQQ" else qld_px)
                    sign = 1 if act["side"] == "BUY" else -1
                    if act["ticker"] == "QQQ":
                        qqq += sign * qty
                    else:
                        qld += sign * qty
                    real_cash -= sign * notional
                    if act["side"] == "BUY":
                        phantom += notional
        self.assertGreater(qld, 26)


class TestDecisionSurvivesRestart(_IsolatedLatchMixin, unittest.TestCase):

    def _resolve(self, vix, session="2026-10-23"):
        return resolve_session_leverage_mode(SPY_BULL["spy_close"], SPY_BULL["spy_sma200"], vix, session)

    def test_restart_mid_session_does_not_relever(self):
        self.assertFalse(self._resolve(20.1))
        reset_leverage_latch()  # server restart: in-process state is gone
        self.assertFalse(self._resolve(19.5), "the persisted off-session keeps it at 1.0x")
        self.assertTrue(self._resolve(19.5, session="2026-10-26"), "the next session may re-lever")

    def test_restart_with_missing_input_keeps_persisted_mode(self):
        self.assertTrue(self._resolve(19.0))
        reset_leverage_latch()
        self.assertTrue(self._resolve(None), "a restart plus a missing input must not dump QLD")

    def test_off_session_is_recorded_with_inputs(self):
        from al_sangmoo.infrastructure.persistence import has_leverage_deleverage
        self._resolve(21.3)
        self.assertTrue(has_leverage_deleverage("2026-10-23"))
        self.assertIn("21.3", _deleverage_reason("2026-10-23"))


class TestDaemonsShareOneDecision(_IsolatedLatchMixin, unittest.TestCase):

    def test_guardian_and_autopilot_agree_and_share_vix_lookup(self):
        from al_sangmoo.domain.risk.portfolio_guardian import PortfolioGuardian
        from al_sangmoo.domain.risk.autopilot_trader import AutoPilotTrader
        from al_sangmoo.core.market_time import previous_us_trading_day, us_equity_session_date
        from datetime import date

        session = us_equity_session_date()
        ref = previous_us_trading_day(date.fromisoformat(session)).isoformat()
        vix = _VixHistory({ref: 15.0}, opens={session: 21.0})
        with patch("al_sangmoo.domain.quant.macro.fetch_spy_trend_regime", return_value=_spy_regime([ref])), \
             patch("yfinance.Ticker", return_value=vix) as ticker:
            g = PortfolioGuardian()._current_leverage_mode()
            a = AutoPilotTrader()._leverage_mode_now()
        self.assertFalse(g)
        self.assertEqual(g, a, "both daemons must see the same leverage mode")
        self.assertEqual(ticker.call_count, 1, "one opening-VIX lookup serves both daemons for the session")


if __name__ == "__main__":
    unittest.main()
