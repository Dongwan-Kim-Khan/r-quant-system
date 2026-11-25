"""
Regression tests for the 2026-10 high-risk review findings.

1. Autopilot satellite BUY timeout must keep the durable intent and must NOT
   refill the same slot with the next candidate.
2. Post-timeout day-book recheck must not confirm a cancelled order, an order
   with a different client_order_id, or an order from a previous session.
3. The autopilot cycle holds ORDER_MUTEX while ordering, calls the broker off the
   event-loop thread, and never blocks the loop on the satellite transition mutex.
4. KIS balance/cash logic has one code path (no pytest-only or per-ticker branch),
   and the paper zero-cash snapshot fallback is reachable again.
5. Ledger reconciliation never runs from a GET; it requires the authenticated POST
   /api/portfolio/sync, which holds ORDER_MUTEX.
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.domain.risk.autopilot_trader import AutoPilotTrader
from al_sangmoo.domain.risk import exit_cooldown
from al_sangmoo.domain.risk.cash_proxy import default_cash_proxy_sleeve
from al_sangmoo.domain.risk.order_guardrail import ORDER_MUTEX
from al_sangmoo.infrastructure import persistence
from al_sangmoo.infrastructure.idempotent_order import match_day_order
from al_sangmoo.infrastructure.brokers.kis_broker import KISBrokerAdapter
from al_sangmoo.infrastructure.brokers import kis_broker as kis_broker_module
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
    macro = {
        "is_bull_regime": True,
        "qqq_close": 500.0,
        "qqq_sma20": 480.0,
        "qqq_composite_rs": 70.0,
        "leverage": {"leverage_mode": False},
    }
    return {
        "ranked_conviction_list": ranked,
        "top_conviction_pick": ranked[0] if ranked else None,
        "top_conviction_runner_up": ranked[1] if len(ranked) > 1 else None,
        "macro": macro,
        "slot_allocation_summary": dict(macro),
    }


class TestAutopilotTimeoutDoesNotRefillSlot(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmpdir.name, "test_high_risk.db")
        db_manager.init_database()
        exit_cooldown.clear()
        default_cash_proxy_sleeve.reset()
        self.autopilot = AutoPilotTrader(check_interval_seconds=10)
        self.autopilot.set_enabled(True)
        self._feed_path = os.path.join(self._tmpdir.name, "dashboard_data.json")
        with open(self._feed_path, "w", encoding="utf-8") as fh:
            json.dump(_feed([_cand("XXX", 100.0, 1), _cand("YYY", 100.0, 2)]), fh)
        self.portfolio = {"holdings": [], "total_equity_usd": 7500.0, "cash_usd": 7500.0}

    async def asyncTearDown(self):
        exit_cooldown.clear()
        default_cash_proxy_sleeve.reset()
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()

    async def _run_cycle(self, place_order):
        base = "al_sangmoo.domain.risk.autopilot_trader"
        with patch(f"{base}.DASHBOARD_JSON", self._feed_path), \
             patch(f"{base}.CONFIRMED_EOD_JSON", os.path.join(self._tmpdir.name, "missing.json")), \
             patch(f"{base}.get_live_portfolio", side_effect=lambda: dict(self.portfolio)), \
             patch(f"{base}.sync_portfolio_prices", side_effect=lambda: self.portfolio), \
             patch(f"{base}.hub.broadcast", new=AsyncMock(return_value=None)), \
             patch(f"{base}.hub.broadcast_delta", new=AsyncMock(return_value=None)), \
             patch(f"{base}.is_us_regular_hours", return_value=True), \
             patch(f"{base}.AutoPilotTrader._ensure_cash_proxy_parked", return_value={"executed": []}), \
             patch(f"{base}.default_kis_broker.is_configured", return_value=True), \
             patch(f"{base}.default_kis_broker.get_live_price", return_value=100.0), \
             patch(f"{base}.default_kis_broker.get_overseas_balance", return_value={
                 "status": "success", "mode": "LIVE_API", "snapshot_complete": True,
                 "cash_available_usd": 7500.0, "total_equity_usd": 7500.0, "holdings": [],
             }), \
             patch("al_sangmoo.domain.reconciliation.check_sync", return_value={"status": "success"}), \
             patch(f"{base}.default_kis_broker.place_order", side_effect=place_order) as mock_place:
            res = await self.autopilot.run_autopilot_cycle(force_scan=False, enforce_entry_schedule=False)
        return res, [c.kwargs["ticker"] for c in mock_place.call_args_list]

    def _buy_intents(self):
        return {
            r["ticker"]: r for r in persistence.get_satellite_order_intents()
            if str(r["side"]).upper() == "BUY"
        }

    async def test_timeout_keeps_intent_and_halts_slot_filling(self):
        def place_order(**kw):
            return {"status": "error", "reason": "ORDER_TIMEOUT_UNCONFIRMED",
                    "client_order_id": kw.get("client_order_id")}

        res, tickers = await self._run_cycle(place_order)

        self.assertEqual(tickers, ["XXX"], "timeout must not advance to the next candidate")
        intents = self._buy_intents()
        self.assertIn("XXX", intents)
        self.assertEqual(intents["XXX"]["status"], "SUBMITTED")
        self.assertTrue(intents["XXX"]["client_order_id"])
        self.assertEqual(res.get("reason"), "BROKER_BUY_TIMEOUT_UNCONFIRMED")

        # Next cycle: the durable intent blocks a re-POST of XXX and still no YYY buy.
        _, tickers2 = await self._run_cycle(place_order)
        self.assertEqual(tickers2, [])

    async def test_exception_during_post_keeps_intent(self):
        def place_order(**kw):
            raise ConnectionError("socket reset after send")

        _, tickers = await self._run_cycle(place_order)

        self.assertEqual(tickers, ["XXX"])
        self.assertEqual(self._buy_intents()["XXX"]["status"], "SUBMITTED")

    async def test_confirmed_rejection_still_advances_to_next_candidate(self):
        def place_order(**kw):
            if kw["ticker"] == "XXX":
                return {"status": "rejected", "reason": "APBK0013", "message": "주문가능금액 부족"}
            return {"status": "submitted", "order_id": "OD-YYY", "client_order_id": kw.get("client_order_id")}

        _, tickers = await self._run_cycle(place_order)

        self.assertEqual(tickers, ["XXX", "YYY"])
        intents = self._buy_intents()
        self.assertNotIn("XXX", intents, "a confirmed rejection must release the intent")
        self.assertEqual(intents["YYY"]["status"], "SUBMITTED")
        self.assertEqual(intents["YYY"]["order_id"], "OD-YYY")

    async def test_cycle_holds_order_mutex_and_orders_off_the_loop(self):
        seen = {}

        def place_order(**kw):
            seen["mutex_locked"] = ORDER_MUTEX.locked()
            seen["on_main_thread"] = threading.current_thread() is threading.main_thread()
            return {"status": "submitted", "order_id": "OD-1", "client_order_id": kw.get("client_order_id")}

        self.assertIs(threading.current_thread(), threading.main_thread())
        await self._run_cycle(place_order)

        self.assertTrue(seen["mutex_locked"], "broker placement must happen under ORDER_MUTEX")
        self.assertFalse(seen["on_main_thread"], "broker HTTP call must not run on the event loop")
        self.assertFalse(ORDER_MUTEX.locked())

    async def test_entry_does_not_block_loop_on_transition_mutex(self):
        base = "al_sangmoo.domain.risk.autopilot_trader"
        held = threading.Event()
        ticks = 0
        ticks_while_held = {}

        def guardian_pass():
            # Simulates the Guardian worker thread holding the mutex for its whole pass.
            with exit_cooldown.SATELLITE_TRANSITION_MUTEX:
                held.set()
                time.sleep(0.4)
                ticks_while_held["n"] = ticks

        holder = threading.Thread(target=guardian_pass, daemon=True)
        holder.start()
        held.wait(2.0)

        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.02)

        async def run_entry():
            try:
                return await self.autopilot._execute_satellite_entry(
                    pick=_cand("XXX", 100.0, 1), slot_rank=1, holdings=[],
                    now_str="2026-10-23 09:31:00", feed=None,
                )
            finally:
                done.set()

        with patch(f"{base}.default_kis_broker.is_configured", return_value=False), \
             patch(f"{base}.get_live_portfolio", side_effect=lambda: dict(self.portfolio)), \
             patch(f"{base}.add_portfolio_buy", return_value=1), \
             patch(f"{base}.sync_portfolio_prices", side_effect=lambda: self.portfolio), \
             patch(f"{base}.hub.broadcast", new=AsyncMock(return_value=None)), \
             patch(f"{base}.hub.broadcast_delta", new=AsyncMock(return_value=None)):
            entry, _ = await asyncio.gather(run_entry(), heartbeat())
        holder.join(2.0)

        self.assertEqual(entry["status"], "success")
        self.assertNotIn("_broadcast", entry)
        self.assertGreaterEqual(
            ticks_while_held.get("n", 0), 5,
            "event loop must keep running while the entry waits for the Guardian's mutex",
        )


def _kis_row(**overrides):
    row = {
        "pdno": "XOM",
        "sll_buy_dvsn_cd": "01",
        "ft_ord_qty": "10",
        "ft_ord_unpr3": "110.00",
        "odno": "OD-OLD",
        "mgco_aptm_odno": "",
        "ord_dt": "20261022",
    }
    row.update(overrides)
    return row


class TestDayBookRecheckMatching(unittest.TestCase):

    def test_cancelled_row_never_confirms(self):
        book = [_kis_row(cncl_yn="Y")]
        self.assertIsNone(match_day_order(book, "XOM", "SELL", 10, 109.0, client_order_id="NEWCID000001"))
        book_exact = [_kis_row(mgco_aptm_odno="NEWCID000001", ord_stat_name="거부")]
        self.assertIsNone(match_day_order(book_exact, "XOM", "SELL", 10, 109.0, client_order_id="NEWCID000001"))

    def test_row_with_different_client_id_is_not_ours(self):
        book = [_kis_row(mgco_aptm_odno="OTHERCID0001", ord_dt="20261023")]
        self.assertIsNone(match_day_order(book, "XOM", "SELL", 10, 109.0, client_order_id="NEWCID000001"))

    def test_previous_session_row_is_skipped(self):
        book = [_kis_row(ord_dt="20261022")]
        self.assertIsNone(match_day_order(
            book, "XOM", "SELL", 10, 109.0, client_order_id="NEWCID000001", min_order_date="20261023",
        ))

    def test_same_session_row_without_client_id_still_matches(self):
        book = [_kis_row(ord_dt="20261023", odno="OD-TODAY")]
        hit = match_day_order(
            book, "XOM", "SELL", 10, 109.0, client_order_id="NEWCID000001", min_order_date="20261023",
        )
        self.assertEqual(hit["order_id"], "OD-TODAY")

    def test_exact_client_id_match_wins(self):
        book = [_kis_row(mgco_aptm_odno="NEWCID000001", ord_dt="20261023", odno="OD-MINE")]
        hit = match_day_order(book, "XOM", "SELL", 10, 109.0, client_order_id="newcid000001")
        self.assertEqual(hit["order_id"], "OD-MINE")


class TestKisBalanceSinglePath(unittest.TestCase):

    def setUp(self):
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmpdir.name, "test_balance.db")
        db_manager.init_database()

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()

    def _balance(self, sll_ruse: float, cash_inquiry: dict = None):
        broker = KISBrokerAdapter()
        broker.is_paper = True
        broker.app_key = "TEST_APP_KEY"
        broker.app_secret = "TEST_APP_SECRET"
        broker.account_no = "12345678"
        broker.account_code = "01"
        broker.token = "MOCK_TOKEN"
        broker.token_expiry = time.time() + 3600
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "rt_cd": "0",
            "output1": [
                {"ovrs_pdno": "DELL", "ovrs_cblc_qty": "4", "pchs_avg_pric": "520.775", "now_pric2": "549.83"},
                {"ovrs_pdno": "CRWD", "ovrs_cblc_qty": "10", "pchs_avg_pric": "251.15", "now_pric2": "262.49"},
            ],
            "output2": {"tot_evlu_amt": "4824.22", "evlu_amt_smtl_amt": "4824.22", "frcr_dncl_amt_2": "0.0"},
        }
        with patch("requests.get", return_value=resp), \
             patch.object(broker, "get_purchasable_amount",
                          return_value=cash_inquiry or {"status": "success", "sll_ruse_psbl_amt": sll_ruse}):
            return broker.get_overseas_balance()

    def test_source_has_no_test_only_or_ticker_specific_branch(self):
        with open(kis_broker_module.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("PYTEST_CURRENT_TEST", src)
        self.assertNotIn('{"CRWD"}', src)

    def test_cash_is_identical_with_and_without_pytest_env(self):
        under_pytest = self._balance(2821.23)
        saved = os.environ.pop("PYTEST_CURRENT_TEST", None)
        try:
            outside_pytest = self._balance(2821.23)
        finally:
            if saved is not None:
                os.environ["PYTEST_CURRENT_TEST"] = saved
        self.assertAlmostEqual(under_pytest["cash_available_usd"], 2821.23, places=2)
        self.assertAlmostEqual(under_pytest["cash_available_usd"], outside_pytest["cash_available_usd"], places=2)
        self.assertAlmostEqual(under_pytest["total_equity_usd"], outside_pytest["total_equity_usd"], places=2)

    def _seed_snapshot_cash(self, cash: float):
        persistence.save_account_snapshot({
            "total_equity_usd": 4824.22 + cash,
            "cash_available_usd": cash,
            "stock_eval_usd": 4824.22,
        })

    def test_paper_failed_cash_inquiry_uses_snapshot_fallback(self):
        self._seed_snapshot_cash(500.0)
        res = self._balance(0.0, cash_inquiry={"status": "error", "message": "timeout"})
        self.assertAlmostEqual(res["cash_available_usd"], 500.0, places=2)
        self.assertAlmostEqual(res["total_equity_usd"], 4824.22 + 500.0, places=2)

    def test_paper_successful_zero_cash_is_not_replaced_by_snapshot(self):
        """2026-11-05: a stale post-buy snapshot cash ($2,028) kept equity inflated for hours."""
        self._seed_snapshot_cash(2028.78)
        res = self._balance(0.0)
        self.assertAlmostEqual(res["cash_available_usd"], 0.0, places=2)
        self.assertAlmostEqual(res["total_equity_usd"], 4824.22, places=2)


class TestReconcileRequiresAuthenticatedPost(unittest.TestCase):

    def setUp(self):
        from fastapi.testclient import TestClient
        from server import app
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmpdir.name, "test_reconcile_auth.db")
        db_manager.init_database()
        self.client = TestClient(app, raise_server_exceptions=False)
        self.router = "al_sangmoo.interfaces.api.routers.portfolio"

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()

    def test_get_with_reconcile_never_runs_check_sync_even_when_auth_armed(self):
        with patch.dict(os.environ, {"REQUIRE_AUTH": "1", "AL_SANGMOO_API_KEY": "test-key"}), \
             patch(f"{self.router}.default_kis_broker.is_configured", return_value=True), \
             patch(f"{self.router}.check_sync") as mock_sync:
            res = self.client.get("/api/portfolio?reconcile=true")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["reconcile"]["status"], "skipped")
        mock_sync.assert_not_called()

    def test_post_sync_rejects_missing_key_and_runs_under_order_mutex(self):
        seen = {}

        def fake_sync(auto_calibrate=True):
            seen["mutex_locked"] = ORDER_MUTEX.locked()
            return {"status": "success", "message": "ok"}

        with patch.dict(os.environ, {"REQUIRE_AUTH": "1", "AL_SANGMOO_API_KEY": "test-key"}), \
             patch(f"{self.router}.default_kis_broker.is_configured", return_value=True), \
             patch(f"{self.router}.check_sync", side_effect=fake_sync) as mock_sync:
            denied = self.client.post("/api/portfolio/sync")
            self.assertEqual(denied.status_code, 401)
            mock_sync.assert_not_called()

            ok = self.client.post("/api/portfolio/sync", headers={"X-API-Key": "test-key"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(seen["mutex_locked"])

    def test_frontend_reconciles_via_authenticated_post(self):
        with open(os.path.join(PROJECT_ROOT, "frontend", "js", "api.js"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("?reconcile=true", src)
        self.assertIn("/api/portfolio/sync`, { method: 'POST', headers: authHeaders()", src)


if __name__ == "__main__":
    unittest.main()
