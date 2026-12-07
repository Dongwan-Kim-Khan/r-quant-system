"""
Unit Tests for AutoPilotTrader (C1-M2 multi-slot + residual QQQ proxy)
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.domain.risk.autopilot_trader import AutoPilotTrader
from al_sangmoo.domain.risk import exit_cooldown
from al_sangmoo.domain.risk.cash_proxy import (
    default_cash_proxy_sleeve,
    is_satellite_entry_in_progress,
)
import db_manager


def _cand(ticker: str, price: float, rank: int) -> dict:
    return {
        "ticker": ticker,
        "name": ticker,
        "price": price,
        "kijun": round(price * 0.9, 2),
        "kijun_26": round(price * 0.9, 2),
        "composite_rs": 85.0 - rank,
        "conviction_score": 90 - rank,
        "bull_score": 90 - rank,
        "conviction_rank": rank,
        "sizing": {
            "eligible": True,
            "shares": 10,
            "is_bull_regime": True,
            "slot_weight": [0.34, 0.33, 0.33][rank - 1],
            "slot_rank": rank,
        },
    }


def _feed(ranked):
    return {
        "ranked_conviction_list": ranked,
        "top_conviction_pick": ranked[0] if ranked else None,
        "top_conviction_runner_up": ranked[1] if len(ranked) > 1 else None,
        "macro": {
            "is_bull_regime": True,
            "qqq_close": 500.0,
            "qqq_sma20": 480.0,
            "qqq_composite_rs": 70.0,
            "leverage": {"leverage_mode": False},
        },
        "slot_allocation_summary": {
            "is_bull_regime": True,
            "qqq_close": 500.0,
            "qqq_sma20": 480.0,
            "qqq_composite_rs": 70.0,
        },
    }


class TestAutoPilotTrader(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        self._test_db_path = os.path.join(self._tmpdir.name, "test_autopilot.db")
        os.environ["AL_SANGMOO_DB_PATH"] = self._test_db_path
        db_manager.init_database()
        exit_cooldown.clear()
        default_cash_proxy_sleeve.reset()
        self.autopilot = AutoPilotTrader(check_interval_seconds=10)
        self._feed_path = os.path.join(self._tmpdir.name, "dashboard_data.json")

    async def asyncTearDown(self):
        exit_cooldown.clear()
        default_cash_proxy_sleeve.reset()
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()

    def _write_feed(self, payload: dict):
        with open(self._feed_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    def test_autopilot_initial_state(self):
        st = self.autopilot.get_status()
        self.assertFalse(st["is_enabled"])
        self.assertFalse(st["is_running"])

    def test_autopilot_toggle(self):
        self.autopilot.set_enabled(False)
        self.assertFalse(self.autopilot.is_enabled)
        self.autopilot.set_enabled(True)
        self.assertTrue(self.autopilot.is_enabled)

    async def test_autopilot_deduplication_guardrail(self):
        with patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order",
            return_value={"status": "submitted", "order_id": "MOCK999"},
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance",
            return_value={
                "holdings": [
                    {"ticker": "CVX", "quantity": 9.0},
                    {"ticker": "XOM", "quantity": 11.0},
                ]
            },
        ):
            res = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=False,
            )
            self.assertIn(res.get("status"), ["skipped", "success"])
            if res.get("status") == "skipped":
                self.assertIn(
                    res.get("reason"),
                    [
                        "ALREADY_IN_WALLET",
                        "ALREADY_IN_BROKER_HOLDINGS",
                        "SLOTS_FULL",
                        "BROKER_SLOTS_FULL",
                        "NO_QUALIFIED_TOP_PICK",
                        "NO_MORE_UNHELD_CANDIDATES",
                        "AUTO_BUY_DISABLED",
                        "NO_ACTION",
                        "MARKET_CLOSED",
                        "BROKER_SNAPSHOT_UNVERIFIED",
                        "QQQ_BELOW_20MA",
                    ],
                )
            self.assertIn("cash_proxy", res)

    async def test_multi_slot_skips_held_rank1_and_fills_rank2_rank3(self):
        """Rank1 already held must NOT early-return; Rank2/3 should be attempted."""
        ranked = [
            _cand("AAA", 100.0, 1),
            _cand("BBB", 50.0, 2),
            _cand("CCC", 25.0, 3),
        ]
        self._write_feed(_feed(ranked))

        portfolio_state = {
            "holdings": [
                {
                    "id": 1,
                    "ticker": "AAA",
                    "quantity": 10.0,
                    "buy_price": 100.0,
                    "current_price": 100.0,
                },
                {
                    "id": 2,
                    "ticker": "QQQ",
                    "quantity": 20.0,
                    "buy_price": 400.0,
                    "current_price": 400.0,
                },
            ],
            "total_equity_usd": 10000.0,
            "cash_usd": 50.0,
        }

        bought = []

        def fake_add_buy(**kwargs):
            bought.append(kwargs["ticker"])
            hid = 100 + len(bought)
            portfolio_state["holdings"].append(
                {
                    "id": hid,
                    "ticker": kwargs["ticker"],
                    "quantity": float(kwargs["quantity"]),
                    "buy_price": float(kwargs["buy_price"]),
                    "current_price": float(kwargs["buy_price"]),
                }
            )
            return hid

        async def fake_broadcast(*_a, **_k):
            return None

        async def fake_broadcast_delta(*_a, **_k):
            return None

        with patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio", side_effect=lambda: dict(portfolio_state, holdings=list(portfolio_state["holdings"]))), \
             patch("al_sangmoo.domain.risk.autopilot_trader.add_portfolio_buy", side_effect=fake_add_buy), \
             patch("al_sangmoo.domain.risk.autopilot_trader.sync_portfolio_prices", side_effect=lambda: portfolio_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.hub.broadcast", new=AsyncMock(side_effect=fake_broadcast)), \
             patch("al_sangmoo.domain.risk.autopilot_trader.hub.broadcast_delta", new=AsyncMock(side_effect=fake_broadcast_delta)), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=False), \
             patch.object(self.autopilot, "_ensure_cash_proxy_parked", return_value={"idle_nav_usd": 2000.0, "executed": []}), \
             patch.object(self.autopilot, "_free_proxy_cash_for_entry", return_value=[{"ticker": "QQQ", "qty": 5}]) as free_proxy:
            self.autopilot.set_enabled(True)
            res = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=False,
            )

        self.assertEqual(res.get("status"), "success")
        self.assertEqual(res.get("reason"), "MULTI_SLOT_ENTRIES")
        self.assertEqual(bought, ["BBB", "CCC"])
        entry_ranks = [e.get("slot_rank") for e in res.get("entries", [])]
        self.assertEqual(entry_ranks, [2, 3])
        # Slot weights for ranks 2/3 in bull (C-2: 34/33/33)
        weights = [e["trade"].get("slot_weight") for e in res.get("entries", [])]
        self.assertEqual(weights, [0.33, 0.33])
        self.assertTrue(free_proxy.called)
        self.assertIn("cash_proxy", res)
        # Must never short-circuit as ALREADY_IN_WALLET for the whole cycle
        self.assertNotEqual(res.get("reason"), "ALREADY_IN_WALLET")

    async def test_residual_proxy_parked_after_partial_slots(self):
        """Even with empty remaining slots and no more candidates, proxy park runs."""
        ranked = [_cand("ONLY", 100.0, 1)]
        self._write_feed(_feed(ranked))
        portfolio_state = {
            "holdings": [
                {
                    "id": 1,
                    "ticker": "ONLY",
                    "quantity": 40.0,
                    "buy_price": 100.0,
                    "current_price": 100.0,
                }
            ],
            "total_equity_usd": 10000.0,
            "cash_usd": 6000.0,
        }
        park = MagicMock(return_value={"idle_nav_usd": 6000.0, "qqq_shares": 15, "executed": []})

        with patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio", return_value=portfolio_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=False), \
             patch.object(self.autopilot, "_ensure_cash_proxy_parked", park):
            self.autopilot.set_enabled(True)
            res = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=False,
            )

        park.assert_called_once()
        self.assertIn("cash_proxy", res)
        skip_reasons = {s.get("reason") for s in res.get("skipped", [])}
        self.assertTrue(
            skip_reasons & {"NO_MORE_UNHELD_CANDIDATES", "SLOTS_FULL", "AUTO_BUY_DISABLED"}
            or res.get("reason") == "NO_MORE_UNHELD_CANDIDATES"
            or res.get("status") in ("skipped", "success")
        )

    async def test_auto_buy_off_still_parks_proxy_and_logs_slots(self):
        ranked = [_cand("AAA", 100.0, 1), _cand("BBB", 50.0, 2)]
        self._write_feed(_feed(ranked))
        portfolio_state = {
            "holdings": [],
            "total_equity_usd": 10000.0,
            "cash_usd": 10000.0,
        }
        park = MagicMock(return_value={"idle_nav_usd": 10000.0, "executed": []})

        with patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio", return_value=portfolio_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=False), \
             patch.object(self.autopilot, "_ensure_cash_proxy_parked", park):
            self.autopilot.set_enabled(False)
            res = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=False,
            )

        park.assert_called_once()
        self.assertEqual(res.get("reason"), "AUTO_BUY_DISABLED")
        disabled = [s for s in res.get("skipped", []) if s.get("reason") == "AUTO_BUY_DISABLED"]
        self.assertGreaterEqual(len(disabled), 2)
        self.assertEqual([s.get("slot_rank") for s in disabled[:2]], [1, 2])

    async def test_submitted_buy_stops_candidate_fanout_and_proxy_parking(self):
        """One accepted live order owns the slot/cash until reconciliation."""
        ranked = [
            _cand("AAA", 100.0, 1),
            _cand("BBB", 50.0, 2),
            _cand("CCC", 25.0, 3),
        ]
        self._write_feed(_feed(ranked))
        portfolio_state = {
            "holdings": [],
            "total_equity_usd": 10000.0,
            "cash_usd": 10000.0,
        }
        park = MagicMock(return_value={"executed": []})

        with patch(
            "al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON",
            self._feed_path,
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio",
            return_value=portfolio_state,
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured",
            return_value=True,
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance",
            return_value={
                "status": "success",
                "snapshot_complete": True,
                "holdings": [],
                "total_equity_usd": 10000.0,
                "cash_available_usd": 10000.0,
            },
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order",
            return_value={
                "status": "submitted",
                "order_id": "LIVE-ACK-1",
                "message": "accepted",
            },
        ) as place_order, patch(
            "al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours",
            return_value=True,
        ), patch.object(
            self.autopilot,
            "_free_proxy_cash_for_entry",
            return_value=[],
        ), patch.object(
            self.autopilot,
            "_ensure_cash_proxy_parked",
            park,
        ):
            self.autopilot.set_enabled(True)
            res = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=False,
            )

        self.assertEqual(res["status"], "submitted")
        self.assertEqual(place_order.call_count, 1)
        self.assertEqual(place_order.call_args.kwargs["ticker"], "AAA")
        park.assert_not_called()
        self.assertEqual(
            res["cash_proxy"]["status"],
            "SKIPPED_PENDING_SATELLITE_ORDER",
        )

    def test_broker_slot_guard_fails_closed_on_partial_snapshot(self):
        with patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured",
            return_value=True,
        ), patch(
            "al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance",
            return_value={
                "status": "partial",
                "snapshot_complete": False,
                "holdings": [],
                "failed_exchanges": [{"exchange": "NYSE"}],
            },
        ):
            blocked = self.autopilot._broker_slot_guard("DELL", 3)

        self.assertEqual(blocked["reason"], "BROKER_SNAPSHOT_UNVERIFIED")

    async def test_async_proxy_sell_does_not_claim_session_and_completes_satellite_buy_on_next_tick(self):
        """
        Regression test for 2026-10-14 Area B state machine bug:
          1. Tick 1 (09:30 ET): Autopilot submits QLD SELL to raise cash for open slot #3 (ANET)
             -> returns CASH_PROXY_SELL_PENDING, does NOT claim daily session, acquires AUTOPILOT_ENTRY authority.
          2. Inter-tick: Guardian _align_cash_proxy_sleeve() and Autopilot _ensure_cash_proxy_parked()
             refuse to re-buy QLD/QQQ both while QLD SELL is SUBMITTED and after check_sync reconciles the fill.
          3. Tick 2 (09:31 ET): Autopilot sees reconciled cash ($1,140), clamps ANET shares to affordable qty (8),
             places ANET BUY order, claims the daily session, and blocks proxy parking until ANET BUY reconciles.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from al_sangmoo.domain import reconciliation
        from al_sangmoo.domain.risk.portfolio_guardian import PortfolioGuardian
        from al_sangmoo.infrastructure import persistence

        persistence.add_portfolio_buy("GEV", 900.0, 2.0, "2026-10-08")
        persistence.add_portfolio_buy("AMD", 240.0, 9.0, "2026-10-08")
        persistence.add_portfolio_buy("QLD", 85.0, 13.0, "2026-10-08")
        persistence.save_account_snapshot({
            "total_equity_usd": 5104.0,
            "cash_available_usd": 0.0,
            "stock_eval_usd": 5104.0,
            "source": "KIS",
            "mode": "LIVE_API",
        })

        ranked = [
            _cand("GEV", 900.0, 1),
            _cand("AMD", 240.0, 2),
            _cand("ANET", 140.0, 3),
        ]
        feed_payload = _feed(ranked)
        feed_payload["signal_session_date"] = "2026-10-13"
        feed_payload["feed_kind"] = "CONFIRMED_EOD"
        self._write_feed(feed_payload)

        t1 = datetime(2026, 10, 14, 9, 30, 50, tzinfo=ZoneInfo("America/New_York"))
        t2 = datetime(2026, 10, 14, 9, 31, 50, tzinfo=ZoneInfo("America/New_York"))
        session_date = "2026-10-14"

        guardian = PortfolioGuardian(check_interval_seconds=10)
        guardian.is_enabled = True
        self.autopilot.set_enabled(True)

        broker_tick1_balance = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5104.0,
            "cash_available_usd": 0.0,
            "stock_eval_usd": 5104.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
                {"ticker": "QLD", "quantity": 13.0, "avg_price": 85.0, "current_price": 87.69},
            ],
        }

        with patch("al_sangmoo.domain.risk.autopilot_trader.CONFIRMED_EOD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_confirmed_eod_feed", return_value={"eligible": True, "reason": "PASS"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value=broker_tick1_balance), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_live_price", side_effect=lambda sym: 87.69 if sym == "QLD" else (500.0 if sym == "QQQ" else 140.0)), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "QLD-SELL-001", "message": "accepted"}) as mock_place_tick1:
            res1 = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=True,
                now=t1,
            )

        self.assertEqual(res1["status"], "submitted")
        self.assertEqual(res1["reason"], "CASH_PROXY_SELL_PENDING")
        self.assertEqual(mock_place_tick1.call_count, 1)
        self.assertEqual(mock_place_tick1.call_args.kwargs["ticker"], "QLD")
        self.assertEqual(mock_place_tick1.call_args.kwargs["side"], "SELL")
        # CRITICAL: Session must NOT be claimed before satellite buy is placed!
        self.assertFalse(persistence.has_autopilot_entry_session(session_date))
        self.assertEqual(default_cash_proxy_sleeve.authority_owner(), "AUTOPILOT_ENTRY")
        self.assertTrue(is_satellite_entry_in_progress())

        # Inter-tick 1: While QLD SELL is still SUBMITTED, Guardian must not park proxy
        self.assertEqual(guardian._align_cash_proxy_sleeve(), [])

        # Inter-tick 2: Broker fills QLD SELL -> $1,140.00 cash raised, check_sync reconciles
        broker_reconciled_balance = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5100.0,
            "cash_available_usd": 1140.0,
            "stock_eval_usd": 3960.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
            ],
        }
        with patch.object(reconciliation.default_kis_broker, "get_overseas_balance", return_value=broker_reconciled_balance), \
             patch.object(reconciliation.default_kis_broker, "get_overseas_order_state", return_value={"status": "FILLED", "terminal": True, "filled_quantity": 13.0, "fill_price": 87.69}):
            sync_res = reconciliation.check_sync(auto_calibrate=True)
        self.assertEqual(sync_res["status"], "success")
        self.assertEqual(persistence.get_proxy_order_intents(), [])

        # CRITICAL: Even after proxy_order_intents is cleared by check_sync, AUTOPILOT_ENTRY
        # authority remains held so neither Guardian nor Autopilot hijacks the $1,140 cash!
        self.assertEqual(default_cash_proxy_sleeve.authority_owner(), "AUTOPILOT_ENTRY")
        self.assertTrue(is_satellite_entry_in_progress())
        self.assertEqual(guardian._align_cash_proxy_sleeve(), [])
        park_res = self.autopilot._ensure_cash_proxy_parked()
        self.assertEqual(park_res.get("executed"), [])
        self.assertEqual(park_res.get("status"), "SKIPPED_PENDING_SATELLITE_ORDER")

        # Tick 2 (09:31 ET): Autopilot runs again, sees $1,140 cash, clamps ANET from 12 -> 8 shares ($1,125.60 <= $1,140),
        # places ANET BUY order, and claims the daily session.
        with patch("al_sangmoo.domain.risk.autopilot_trader.CONFIRMED_EOD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_confirmed_eod_feed", return_value={"eligible": True, "reason": "PASS"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value=broker_reconciled_balance), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_live_price", return_value=140.0), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_pre_trade_guardrail", return_value={"allowed": True, "reason": "OK"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "ANET-BUY-001", "message": "accepted"}) as mock_place_tick2:
            res2 = await self.autopilot.run_autopilot_cycle(
                force_scan=False,
                enforce_entry_schedule=True,
                now=t2,
            )

        self.assertEqual(res2["status"], "submitted")
        self.assertEqual(res2["reason"], "BROKER_BUY_AWAITING_RECONCILIATION")
        self.assertEqual(mock_place_tick2.call_count, 1)
        self.assertEqual(mock_place_tick2.call_args.kwargs["ticker"], "ANET")
        self.assertEqual(mock_place_tick2.call_args.kwargs["side"], "BUY")
        self.assertEqual(mock_place_tick2.call_args.kwargs["qty"], 8)
        self.assertTrue(persistence.has_autopilot_entry_session(session_date))

        # While ANET BUY intent is SUBMITTED in satellite_order_intents, proxy parking is still blocked
        self.assertTrue(is_satellite_entry_in_progress())
        self.assertEqual(guardian._align_cash_proxy_sleeve(), [])
        self.assertEqual(self.autopilot._ensure_cash_proxy_parked().get("executed"), [])

        # Once ANET BUY fills and reconciles, satellite_order_intents clears and is_satellite_entry_in_progress becomes False
        broker_after_anet_fill = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5100.0,
            "cash_available_usd": 20.0,
            "stock_eval_usd": 5080.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
                {"ticker": "ANET", "quantity": 8.0, "avg_price": 140.0, "current_price": 140.0},
            ],
        }
        with patch.object(reconciliation.default_kis_broker, "get_overseas_balance", return_value=broker_after_anet_fill), \
             patch.object(reconciliation.default_kis_broker, "get_overseas_order_state", return_value={"status": "FILLED", "terminal": True, "filled_quantity": 8.0, "fill_price": 140.0}):
            reconciliation.check_sync(auto_calibrate=True)

        self.assertEqual(persistence.get_satellite_order_intents(), [])
        self.assertFalse(is_satellite_entry_in_progress())

    async def test_window_expiration_with_pending_proxy_sell_claims_session_fail_closed(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from al_sangmoo.infrastructure import persistence

        session_date = "2026-10-14"
        self.autopilot._pending_entry_sessions.add(session_date)
        default_cash_proxy_sleeve.acquire_authority("AUTOPILOT_ENTRY")

        after_window = datetime(2026, 10, 14, 10, 1, 0, tzinfo=ZoneInfo("America/New_York"))
        res = await self.autopilot.run_autopilot_cycle(
            force_scan=False,
            enforce_entry_schedule=True,
            now=after_window,
        )
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "OUTSIDE_DAILY_ENTRY_WINDOW")
        self.assertTrue(persistence.has_autopilot_entry_session(session_date))
        self.assertIsNone(default_cash_proxy_sleeve.authority_owner())

    def test_reconciliation_persists_all_cash_snapshot_when_last_proxy_holding_sold(self):
        from al_sangmoo.domain import reconciliation
        from al_sangmoo.infrastructure import persistence

        persistence.add_portfolio_buy("QLD", 85.0, 13.0, "2026-10-08")
        persistence.save_account_snapshot({
            "total_equity_usd": 1105.0,
            "cash_available_usd": 0.0,
            "stock_eval_usd": 1105.0,
            "source": "HOLDINGS",
            "mode": "LIVE_API",
        })
        all_cash_balance = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "cash_available_usd": 1140.0,
            "holdings": [],
        }
        with patch.object(reconciliation.default_kis_broker, "get_overseas_balance", return_value=all_cash_balance):
            reconciliation.check_sync(auto_calibrate=True)

        snap = persistence.load_account_snapshot()
        self.assertEqual(persistence.get_live_portfolio()["holdings"], [])
        self.assertAlmostEqual(float(snap["cash_available_usd"]), 1140.0)
        self.assertAlmostEqual(float(snap["total_equity_usd"]), 1140.0)

    async def test_cascading_qld_then_qqq_proxy_liquidation_across_three_ticks(self):
        """
        When QLD alone cannot fund the open satellite slot, Autopilot liquidates QLD on Tick 1,
        reconciles, liquidates QQQ on Tick 2, reconciles, and submits the satellite BUY on Tick 3
        without claiming the session early or letting Guardian/Autopilot hijack intermediate cash.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from al_sangmoo.domain import reconciliation
        from al_sangmoo.domain.risk.portfolio_guardian import PortfolioGuardian
        from al_sangmoo.infrastructure import persistence

        persistence.add_portfolio_buy("GEV", 900.0, 2.0, "2026-10-08")
        persistence.add_portfolio_buy("AMD", 240.0, 9.0, "2026-10-08")
        persistence.add_portfolio_buy("QLD", 80.0, 5.0, "2026-10-08")
        persistence.add_portfolio_buy("QQQ", 500.0, 2.0, "2026-10-08")
        persistence.save_account_snapshot({
            "total_equity_usd": 5360.0,
            "cash_available_usd": 0.0,
            "stock_eval_usd": 5360.0,
            "source": "KIS",
            "mode": "LIVE_API",
        })

        ranked = [
            _cand("GEV", 900.0, 1),
            _cand("AMD", 240.0, 2),
            _cand("ANET", 140.0, 3),
        ]
        feed_payload = _feed(ranked)
        feed_payload["signal_session_date"] = "2026-10-13"
        feed_payload["feed_kind"] = "CONFIRMED_EOD"
        self._write_feed(feed_payload)

        t1 = datetime(2026, 10, 14, 9, 57, 0, tzinfo=ZoneInfo("America/New_York"))
        t2 = datetime(2026, 10, 14, 9, 58, 0, tzinfo=ZoneInfo("America/New_York"))
        t3 = datetime(2026, 10, 14, 9, 59, 0, tzinfo=ZoneInfo("America/New_York"))
        session_date = "2026-10-14"

        guardian = PortfolioGuardian(check_interval_seconds=10)
        guardian.is_enabled = True
        self.autopilot.set_enabled(True)

        bal_tick1 = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5360.0,
            "cash_available_usd": 0.0,
            "stock_eval_usd": 5360.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
                {"ticker": "QLD", "quantity": 5.0, "avg_price": 80.0, "current_price": 80.0},
                {"ticker": "QQQ", "quantity": 2.0, "avg_price": 500.0, "current_price": 500.0},
            ],
        }
        with patch("al_sangmoo.domain.risk.autopilot_trader.CONFIRMED_EOD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_confirmed_eod_feed", return_value={"eligible": True, "reason": "PASS"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value=bal_tick1), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_live_price", side_effect=lambda sym: 80.0 if sym == "QLD" else (500.0 if sym == "QQQ" else 140.0)), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "QLD-SELL-1", "message": "accepted"}) as p1:
            res1 = await self.autopilot.run_autopilot_cycle(force_scan=False, enforce_entry_schedule=True, now=t1)

        self.assertEqual(res1["reason"], "CASH_PROXY_SELL_PENDING")
        self.assertEqual(p1.call_count, 1)
        self.assertEqual(p1.call_args.kwargs["ticker"], "QLD")
        self.assertFalse(persistence.has_autopilot_entry_session(session_date))
        self.assertEqual(guardian._repark_exit_proceeds(500.0), [])

        # Reconcile QLD sell ($400 cash raised; still need ~$1,000 from QQQ)
        bal_tick2 = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5360.0,
            "cash_available_usd": 400.0,
            "stock_eval_usd": 4960.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
                {"ticker": "QQQ", "quantity": 2.0, "avg_price": 500.0, "current_price": 500.0},
            ],
        }
        with patch.object(reconciliation.default_kis_broker, "get_overseas_balance", return_value=bal_tick2), \
             patch.object(reconciliation.default_kis_broker, "get_overseas_order_state", return_value={"status": "FILLED", "terminal": True, "filled_quantity": 5.0, "fill_price": 80.0}):
            reconciliation.check_sync(auto_calibrate=True)

        self.assertTrue(is_satellite_entry_in_progress())
        self.assertEqual(guardian._align_cash_proxy_sleeve(), [])

        # Tick 2: submits QQQ sell
        with patch("al_sangmoo.domain.risk.autopilot_trader.CONFIRMED_EOD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_confirmed_eod_feed", return_value={"eligible": True, "reason": "PASS"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value=bal_tick2), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_live_price", side_effect=lambda sym: 80.0 if sym == "QLD" else (500.0 if sym == "QQQ" else 140.0)), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "QQQ-SELL-1", "message": "accepted"}) as p2:
            res2 = await self.autopilot.run_autopilot_cycle(force_scan=False, enforce_entry_schedule=True, now=t2)

        self.assertEqual(res2["reason"], "CASH_PROXY_SELL_PENDING")
        self.assertEqual(p2.call_count, 1)
        self.assertEqual(p2.call_args.kwargs["ticker"], "QQQ")
        self.assertFalse(persistence.has_autopilot_entry_session(session_date))

        # Reconcile QQQ sell ($1,400 total cash available)
        bal_tick3 = {
            "status": "success",
            "mode": "LIVE_API",
            "snapshot_complete": True,
            "total_equity_usd": 5360.0,
            "cash_available_usd": 1400.0,
            "stock_eval_usd": 3960.0,
            "holdings": [
                {"ticker": "GEV", "quantity": 2.0, "avg_price": 900.0, "current_price": 900.0},
                {"ticker": "AMD", "quantity": 9.0, "avg_price": 240.0, "current_price": 240.0},
            ],
        }
        with patch.object(reconciliation.default_kis_broker, "get_overseas_balance", return_value=bal_tick3), \
             patch.object(reconciliation.default_kis_broker, "get_overseas_order_state", return_value={"status": "FILLED", "terminal": True, "filled_quantity": 2.0, "fill_price": 500.0}):
            reconciliation.check_sync(auto_calibrate=True)

        # Tick 3: submits ANET BUY (9 shares @ $140 * 1.005 = $1,266.30 <= $1,400) and claims session
        with patch("al_sangmoo.domain.risk.autopilot_trader.CONFIRMED_EOD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_confirmed_eod_feed", return_value={"eligible": True, "reason": "PASS"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value=bal_tick3), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_live_price", return_value=140.0), \
             patch("al_sangmoo.domain.risk.autopilot_trader.validate_pre_trade_guardrail", return_value={"allowed": True, "reason": "OK"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "ANET-BUY-1", "message": "accepted"}) as p3:
            res3 = await self.autopilot.run_autopilot_cycle(force_scan=False, enforce_entry_schedule=True, now=t3)

        self.assertEqual(res3["status"], "submitted")
        self.assertEqual(res3["reason"], "BROKER_BUY_AWAITING_RECONCILIATION")
        self.assertEqual(p3.call_args.kwargs["ticker"], "ANET")
        self.assertEqual(p3.call_args.kwargs["qty"], 9)
        self.assertTrue(persistence.has_autopilot_entry_session(session_date))

    async def test_affordable_shares_clamping_handles_per_share_rounding_and_sync_proxy_liquidation(self):
        """
        When exec_price=100.70, round(100.70 * 1.005, 2) == 101.20, so 1012.02 // 101.20 == 10,
        but round(10 * 100.70 * 1.005, 2) == 1012.04 > 1012.02. Clamping must step down to 9 shares
        and also work when proxy holdings were just liquidated synchronously in the same call.
        """
        pick = {
            "ticker": "ANET",
            "name": "ANET",
            "price": 100.70,
            "sizing": {"shares": 12, "slot_rank": 3, "slot_weight": 0.33, "regime": "BULL"},
        }
        holdings = [
            {"id": 1, "ticker": "QLD", "quantity": 10.0, "buy_price": 80.0, "current_price": 80.0, "status": "HOLDING"},
        ]
        port_state = {
            "holdings": holdings,
            "total_equity_usd": 4000.0,
            "cash_usd": 212.02,
        }
        with patch("al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio", return_value=port_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=False), \
             patch.object(self.autopilot, "_free_proxy_cash_for_entry", return_value=[{"ticker": "QLD", "qty": 10, "fill_price": 80.0}]), \
             patch("al_sangmoo.domain.risk.autopilot_trader.add_portfolio_buy", return_value=99) as mock_buy, \
             patch("al_sangmoo.domain.risk.autopilot_trader.sync_portfolio_prices", return_value=port_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.hub.broadcast", new=AsyncMock()), \
             patch("al_sangmoo.domain.risk.autopilot_trader.hub.broadcast_delta", new=AsyncMock()):
            self.autopilot.set_enabled(True)
            res = await self.autopilot._execute_satellite_entry(
                pick=pick,
                slot_rank=3,
                holdings=holdings,
                now_str="2026-10-14 09:31:00",
            )

        self.assertEqual(res["status"], "success")
        self.assertEqual(mock_buy.call_count, 1)
        self.assertEqual(mock_buy.call_args.kwargs["quantity"], 9.0)

    async def test_durable_satellite_buy_intent_blocks_duplicate_order_after_in_memory_ttl_or_restart(self):
        """
        If satellite_order_intents has an active BUY row for ticker (e.g. after a restart or >300s open order),
        _execute_satellite_entry must return BROKER_BUY_PENDING without placing a duplicate broker order.
        """
        from al_sangmoo.infrastructure import persistence

        persistence.claim_satellite_order_intent(
            ticker="ANET",
            side="BUY",
            quantity=8.0,
            price=140.0,
            owner="AUTOPILOT",
            exchange="NYSE",
            client_order_id="CID-ANET-1",
            baseline_quantity=0.0,
        )
        persistence.mark_satellite_order_submitted("ANET", "BUY", "ORD-ANET-1", "CID-ANET-1")
        self.autopilot._pending_proxy_orders.clear()

        pick = {
            "ticker": "ANET",
            "name": "ANET",
            "price": 140.0,
            "sizing": {"shares": 8, "slot_rank": 3, "slot_weight": 0.33, "regime": "BULL"},
        }
        with patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order") as mock_place:
            res = await self.autopilot._execute_satellite_entry(
                pick=pick,
                slot_rank=3,
                holdings=[],
                now_str="2026-10-14 09:36:00",
            )

        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "BROKER_BUY_PENDING")
        mock_place.assert_not_called()

    async def test_enforce_entry_schedule_false_releases_authority_when_last_slot_buy_submitted(self):
        """
        When run_autopilot_cycle(enforce_entry_schedule=False) submits the final satellite BUY,
        AUTOPILOT_ENTRY in-memory authority must be released so that once satellite_order_intents
        reconciles, is_satellite_entry_in_progress() returns False.
        """
        from al_sangmoo.infrastructure import persistence

        default_cash_proxy_sleeve.acquire_authority("AUTOPILOT_ENTRY")
        ranked = [_cand("AAA", 100.0, 1)]
        self._write_feed(_feed(ranked))
        portfolio_state = {
            "holdings": [],
            "total_equity_usd": 10000.0,
            "cash_usd": 10000.0,
        }
        with patch("al_sangmoo.domain.risk.autopilot_trader.DASHBOARD_JSON", self._feed_path), \
             patch("al_sangmoo.domain.risk.autopilot_trader.get_live_portfolio", return_value=portfolio_state), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.is_configured", return_value=True), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.get_overseas_balance", return_value={"status": "success", "snapshot_complete": True, "holdings": [], "total_equity_usd": 10000.0, "cash_available_usd": 10000.0}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.default_kis_broker.place_order", return_value={"status": "submitted", "order_id": "AAA-BUY-1", "message": "accepted"}), \
             patch("al_sangmoo.domain.risk.autopilot_trader.is_us_regular_hours", return_value=True):
            self.autopilot.set_enabled(True)
            res = await self.autopilot.run_autopilot_cycle(force_scan=False, enforce_entry_schedule=False)

        self.assertEqual(res["status"], "submitted")
        self.assertIsNone(default_cash_proxy_sleeve.authority_owner())
        self.assertTrue(is_satellite_entry_in_progress())
        persistence.clear_satellite_order_intent("AAA", "BUY")
        self.assertFalse(is_satellite_entry_in_progress())


if __name__ == "__main__":
    unittest.main()


