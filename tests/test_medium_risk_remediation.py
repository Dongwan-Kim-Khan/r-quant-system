"""
Regression tests for the 2026-10 review's medium-risk findings.

- The dashboard endpoint runs its yfinance/SQLite work off the event loop.
- Concurrent sells of the same lot cannot lose an update (read-modify-write is
  done under an IMMEDIATE transaction).
- Cross-site POSTs (CSRF) and foreign Host headers (DNS rebinding) are rejected, and a
  DB file name can no longer switch API-key auth off.
- A configured broker's balance errors are surfaced, never replaced by a fake $100k.
- USD cash/PnL above $5,000-$10,000 is not mistaken for KRW and divided by ~1380.
- Live MSI re-evaluation keeps the broadcast-scored NLP/shock points (no phantom shocks),
  and conviction RS uses fixed units (no score cliff at |RS| = 1.5).
- EOD signals must come from exactly the previous NYSE session (a missed session is
  stale), and KIS daily bars answered for another symbol are rejected.
- An unfilled satellite BUY no longer blocks the Guardian's QLD deleverage (risk
  reduction), while re-parking cash stays blocked.
- KIS token issue backs off after a failure (EGW00133 re-reads the shared cache), and
  a day book / balance is only "complete" when every query and page was read.
- Order API fields cannot bypass the guardrail: caps only tighten, price/qty/type/exchange
  are validated and broker-bound quantities are whole shares.
- Manual broker orders hold a durable intent while pending (no duplicate POST, visible to
  Guardian/Autopilot), and /reset refuses to wipe a ledger linked to a KIS account.
- Placeholder macro gauges (fetch failed) are flagged, never cached/served as live data,
  never used to re-score MSI, and the terminal shows no hard-coded market prices.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from al_sangmoo.infrastructure import persistence
import db_manager


class _TempDbMixin:

    def _setup_db(self, name: str):
        self._prev_db = os.environ.get("AL_SANGMOO_DB_PATH")
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AL_SANGMOO_DB_PATH"] = os.path.join(self._tmpdir.name, name)
        db_manager.init_database()

    def _teardown_db(self):
        if self._prev_db is None:
            os.environ.pop("AL_SANGMOO_DB_PATH", None)
        else:
            os.environ["AL_SANGMOO_DB_PATH"] = self._prev_db
        self._tmpdir.cleanup()


class TestDashboardDoesNotBlockLoop(unittest.IsolatedAsyncioTestCase):

    async def test_macro_gauge_fetch_runs_off_the_event_loop(self):
        from al_sangmoo.interfaces.api.routers import dashboard

        seen = {}

        def gauges():
            seen["on_main_thread"] = threading.current_thread() is threading.main_thread()
            return None

        with patch.object(dashboard, "get_feed_cache", return_value={"macro": {}, "kpis": {}}), \
             patch.object(dashboard, "get_live_macro_gauges", side_effect=gauges):
            data = await dashboard.get_dashboard_data()

        self.assertIn("macro", data)
        self.assertFalse(seen["on_main_thread"], "yfinance macro fetch must not run on the event loop")


class TestConcurrentSellNoLostUpdate(_TempDbMixin, unittest.TestCase):

    def setUp(self):
        self._setup_db("test_sell_race.db")
        self.holding_id = persistence.add_portfolio_buy(
            ticker="XOM", buy_price=100.0, quantity=10.0, buy_date="2026-10-20",
        )

    def tearDown(self):
        self._teardown_db()

    def test_two_partial_sells_of_one_lot_both_apply(self):
        original_clean = persistence._clean_trade_reason
        a_has_read = threading.Event()
        errors = []

        def slow_clean(reason):
            # Runs between the SELECT and the UPDATE: stall seller A after it has read qty=10.
            if threading.current_thread().name == "seller-A":
                a_has_read.set()
                time.sleep(0.4)
            return original_clean(reason)

        def sell(name):
            try:
                persistence.record_portfolio_sell_quantity(
                    holding_id=self.holding_id, sell_price=110.0, quantity=5.0, reason=name,
                )
            except Exception as exc:  # pragma: no cover - surfaced via assertion
                errors.append(exc)

        with patch.object(persistence, "_clean_trade_reason", side_effect=slow_clean):
            a = threading.Thread(target=sell, args=("seller-A",), name="seller-A")
            a.start()
            a_has_read.wait(2.0)
            b = threading.Thread(target=sell, args=("seller-B",), name="seller-B")
            b.start()
            a.join(5.0)
            b.join(5.0)

        self.assertEqual(errors, [])
        with persistence.get_connection() as conn:
            lot = conn.execute(
                "SELECT status, quantity FROM my_portfolio WHERE id = ?", (self.holding_id,)
            ).fetchone()
            sold = conn.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM trade_history WHERE holding_id = ?",
                (self.holding_id,),
            ).fetchone()[0]
        self.assertEqual(float(sold), 10.0)
        self.assertEqual(lot["status"], "SOLD", "both 5-share sells must apply: the lot is fully closed")

    def test_full_close_cannot_be_recorded_twice(self):
        self.assertTrue(persistence.record_portfolio_sell(self.holding_id, 110.0, reason="first"))
        self.assertFalse(persistence.record_portfolio_sell(self.holding_id, 111.0, reason="second"))
        with persistence.get_connection() as conn:
            rows = conn.execute(
                "SELECT COUNT(*) FROM trade_history WHERE holding_id = ?", (self.holding_id,)
            ).fetchone()[0]
        self.assertEqual(rows, 1)


class TestCsrfAndDnsRebindingGuard(_TempDbMixin, unittest.TestCase):

    def setUp(self):
        from fastapi.testclient import TestClient
        from server import app
        self._setup_db("test_csrf_guard.db")
        self.client = TestClient(app, raise_server_exceptions=False)
        persistence.add_portfolio_buy(ticker="XOM", buy_price=100.0, quantity=10.0, buy_date="2026-10-20")

    def tearDown(self):
        self._teardown_db()

    def _holding_count(self):
        return len(persistence.get_live_portfolio().get("holdings", []))

    def test_cross_site_post_is_blocked_and_ledger_kept(self):
        res = self.client.post("/api/portfolio/reset", headers={"Origin": "http://evil.com"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self._holding_count(), 1)

    def test_null_origin_post_is_blocked(self):
        res = self.client.post("/api/portfolio/reset", headers={"Origin": "null"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self._holding_count(), 1)

    def test_foreign_host_header_is_rejected(self):
        res = self.client.get("/api/portfolio", headers={"Host": "evil.com:8000"})
        self.assertEqual(res.status_code, 400)

    def test_dns_rebound_same_origin_post_is_blocked(self):
        res = self.client.post(
            "/api/portfolio/reset",
            headers={"Host": "evil.com:8000", "Origin": "http://evil.com:8000"},
        )
        self.assertIn(res.status_code, (400, 403))
        self.assertEqual(self._holding_count(), 1)

    def test_terminal_origin_and_scripts_still_work(self):
        ok = self.client.get("/api/portfolio", headers={"Host": "localhost:8000", "Origin": "http://localhost:8000"})
        self.assertEqual(ok.status_code, 200)
        same_origin = self.client.post(
            "/api/portfolio/sync", headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
        )
        self.assertNotEqual(same_origin.status_code, 403)
        no_origin = self.client.post("/api/portfolio/reset")  # curl/script: no Origin header
        self.assertEqual(no_origin.status_code, 200)

    def test_extra_allowed_host_via_env(self):
        with patch.dict(os.environ, {"AL_SANGMOO_ALLOWED_HOSTS": "myquant.internal"}):
            res = self.client.get("/api/portfolio", headers={"Host": "myquant.internal:8000"})
        self.assertEqual(res.status_code, 200)


class TestNoFabricatedBalance(unittest.TestCase):

    def _configured_broker(self):
        from al_sangmoo.infrastructure.brokers.kis_broker import KISBrokerAdapter
        return KISBrokerAdapter(app_key="k", app_secret="s", account_no="12345678", mode="vps")

    def test_broker_error_is_reported_not_faked(self):
        broker = self._configured_broker()
        with patch.object(broker, "get_overseas_balance",
                          return_value={"status": "error", "message": "EGW00123 token expired"}):
            res = broker.get_account_balance()
        self.assertEqual(res["status"], "error")
        self.assertNotIn("total_equity_usd", res)
        self.assertEqual(res["message"], "EGW00123 token expired")

    def test_partial_snapshot_keeps_real_numbers(self):
        broker = self._configured_broker()
        partial = {
            "status": "partial", "mode": "VIRTUAL_PAPER", "snapshot_complete": False,
            "total_equity_usd": 7200.0, "cash_available_usd": 300.0, "stock_eval_usd": 6900.0,
            "holdings": [{"ticker": "DELL"}],
        }
        with patch.object(broker, "get_overseas_balance", return_value=partial):
            res = broker.get_account_balance()
        self.assertEqual(res["status"], "partial")
        self.assertFalse(res["snapshot_complete"])
        self.assertEqual(res["total_equity_usd"], 7200.0)

    def test_balance_route_returns_502_on_broker_error(self):
        from fastapi.testclient import TestClient
        from server import app
        with patch("al_sangmoo.interfaces.api.routers.broker.default_kis_broker.get_account_balance",
                   return_value={"status": "error", "message": "gateway down", "holdings": []}):
            res = TestClient(app, raise_server_exceptions=False).get("/api/broker/balance")
        self.assertEqual(res.status_code, 502)
        self.assertEqual(res.json()["detail"], "gateway down")


class TestNoMagnitudeCurrencyGuess(_TempDbMixin, unittest.TestCase):

    def setUp(self):
        self._setup_db("test_currency.db")

    def tearDown(self):
        self._teardown_db()

    def test_all_cash_account_above_10k_keeps_usd_cash(self):
        from al_sangmoo.domain.risk.cash_proxy import reconcile_overseas_nav
        rec = reconcile_overseas_nav(holdings_eval=0.0, equity=10500.0, cash=10500.0, stock_eval=0.0)
        self.assertEqual(rec["cash_available_usd"], 10500.0)
        self.assertEqual(rec["total_equity_usd"], 10500.0)

    def test_mostly_cash_account_keeps_usd_cash(self):
        from al_sangmoo.domain.risk.cash_proxy import reconcile_overseas_nav
        rec = reconcile_overseas_nav(holdings_eval=900.0, equity=11400.0, cash=10500.0, stock_eval=900.0)
        self.assertEqual(rec["cash_available_usd"], 10500.0)
        self.assertEqual(rec["total_equity_usd"], 11400.0)

    def test_all_cash_account_with_krw_whole_account_equity_uses_cash(self):
        from al_sangmoo.domain.risk.cash_proxy import reconcile_overseas_nav
        rec = reconcile_overseas_nav(holdings_eval=0.0, equity=14_490_000.0, cash=10500.0, stock_eval=0.0)
        self.assertEqual(rec["total_equity_usd"], 10500.0)

    def test_krw_equity_with_holdings_still_converted(self):
        from al_sangmoo.domain.risk.cash_proxy import reconcile_overseas_nav
        rec = reconcile_overseas_nav(holdings_eval=7000.0, equity=7000.0 * 1380.0, cash=500.0, stock_eval=7000.0)
        self.assertAlmostEqual(rec["total_equity_usd"], 7000.0, places=0)

    def test_snapshot_round_trip_keeps_large_usd_pnl(self):
        persistence.save_account_snapshot({
            "total_equity_usd": 20000.0, "cash_available_usd": 1000.0, "stock_eval_usd": 19000.0,
            "realized_pnl_usd": -5200.0, "unrealized_pnl_usd": 6100.0, "total_pnl_usd": 900.0,
        })
        snap = persistence.load_account_snapshot()
        self.assertEqual(float(snap["realized_pnl_usd"]), -5200.0)
        self.assertEqual(float(snap["unrealized_pnl_usd"]), 6100.0)


class TestMsiReevaluationAndRsUnits(unittest.TestCase):

    GAUGES = {
        "us10y": {"val": 4.0}, "vix": {"val": 16.0}, "wti": {"val": 70.0}, "dxy": {"val": 99.0},
    }

    def test_reevaluation_without_shocks_adds_no_phantom_points(self):
        from al_sangmoo.domain.quant.macro import evaluate_macro_stance, reevaluate_macro_climate
        base = evaluate_macro_stance(gauges=self.GAUGES, transcript="시장 이야기", title="오늘의 시장")
        self.assertEqual(base["msi_breakdown"]["m_shock"], 0.0)
        live = reevaluate_macro_climate(base, self.GAUGES)
        self.assertEqual(live["msi_score"], base["msi_score"])
        self.assertEqual(live["msi_breakdown"]["m_nlp"], base["msi_breakdown"]["m_nlp"])
        again = reevaluate_macro_climate(live, self.GAUGES)
        self.assertEqual(again["msi_score"], base["msi_score"], "re-evaluation must be idempotent")

    def test_reevaluation_keeps_real_shock_points_and_updates_gauges(self):
        from al_sangmoo.domain.quant.macro import evaluate_macro_stance, reevaluate_macro_climate
        base = evaluate_macro_stance(gauges=self.GAUGES, transcript="중동 전쟁 우려", title="지정학 리스크")
        self.assertEqual(base["msi_breakdown"]["m_shock"], 6.0)
        hot = dict(self.GAUGES, vix={"val": 26.0})
        live = reevaluate_macro_climate(base, hot)
        self.assertEqual(live["msi_breakdown"]["m_shock"], 6.0)
        self.assertEqual(live["msi_breakdown"]["vix_pts"], 15.0)

    def test_conviction_rs_has_no_cliff_at_one_point_five(self):
        from al_sangmoo.domain.quant.conviction_engine import calculate_composite_conviction_score
        kw = dict(bull_score=80, flow_score=60, msi_score=40, kijun_gap_pct=1.0,
                  is_macro_tailwind=False, vol_ratio=0.8, is_weekly_bull=True)
        weak = calculate_composite_conviction_score(composite_rs=0.10, **kw)
        s149 = calculate_composite_conviction_score(composite_rs=1.49, **kw)
        s151 = calculate_composite_conviction_score(composite_rs=1.51, **kw)
        self.assertGreaterEqual(s151, s149)
        self.assertGreater(s149, weak)

    def test_conviction_rs3m_fallback_is_monotonic(self):
        from al_sangmoo.domain.quant.conviction_engine import calculate_composite_conviction_score
        kw = dict(bull_score=80, flow_score=60, msi_score=40, kijun_gap_pct=1.0,
                  is_macro_tailwind=False, vol_ratio=0.8, is_weekly_bull=True)
        self.assertGreater(
            calculate_composite_conviction_score(rs_3m=10.0, **kw),
            calculate_composite_conviction_score(rs_3m=1.2, **kw),
        )
        self.assertLess(
            calculate_composite_conviction_score(rs_3m=-10.0, **kw),
            calculate_composite_conviction_score(rs_3m=-1.2, **kw),
        )

    def test_rs3m_fallback_gate_compares_in_same_units(self):
        from al_sangmoo.domain.quant.conviction_engine import rank_and_select_top_picks

        def cand(ticker, rs_3m):
            return {"ticker": ticker, "price": 50.0, "score": 85, "rs_3m": rs_3m,
                    "kijun": 48.0, "kijun_gap_pct": 4.0}

        res = rank_and_select_top_picks(
            [cand("WEAK", 12.5), cand("STRONG", 25.0)], qqq_composite_rs=0.20,
        )
        ranked = {c["ticker"] for c in res["ranked_candidates"]}
        self.assertIn("STRONG", ranked, "+25% beats QQQ's +20%")
        self.assertNotIn("WEAK", ranked, "+12.5% does not beat QQQ's +20%")


class TestEodSessionContinuity(unittest.TestCase):

    @staticmethod
    def _feed(signal_day: str) -> dict:
        import hashlib
        import json
        rows = [{"ticker": "XOM", "bar_date": signal_day, "close": 110.0}]
        canonical = json.dumps(sorted(rows, key=lambda r: r["ticker"]), sort_keys=True, separators=(",", ":"))
        return {
            "signal_session_date": signal_day,
            "signal_is_eod_confirmed": True,
            "signal_source_rows": rows,
            "signal_source_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        }

    def test_entry_requires_previous_session_signal(self):
        from al_sangmoo.domain.risk.autopilot_trader import validate_confirmed_eod_feed
        self.assertEqual(validate_confirmed_eod_feed(self._feed("2026-10-21"), "2026-10-22")["reason"], "PASS")
        stale = validate_confirmed_eod_feed(self._feed("2026-10-20"), "2026-10-22")
        self.assertFalse(stale["eligible"])
        self.assertEqual(stale["reason"], "STALE_EOD_FEED")

    def test_weekend_and_holiday_gaps_are_not_stale(self):
        from al_sangmoo.domain.risk.autopilot_trader import validate_confirmed_eod_feed
        self.assertEqual(validate_confirmed_eod_feed(self._feed("2026-10-23"), "2026-10-26")["reason"], "PASS")
        # Thanksgiving 2026-11-26 is closed: Wednesday's EOD feeds Black Friday's open.
        self.assertEqual(validate_confirmed_eod_feed(self._feed("2026-11-25"), "2026-11-27")["reason"], "PASS")

    def test_provenance_confirms_only_latest_completed_session(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from generate_dashboard_feed import derive_signal_provenance
        et = ZoneInfo("America/New_York")

        def prov(bar_day, clock):
            return derive_signal_provenance(
                chart_data={"XOM": {"candles": [{"time": bar_day, "close": 110.0}]}},
                ranked_candidates=[{"ticker": "XOM"}],
                signal_clock_et=clock,
            )

        thu_morning = datetime(2026, 10, 22, 9, 6, tzinfo=et)
        self.assertFalse(prov("2026-10-20", thu_morning)["is_confirmed"], "10-21 session is missing")
        self.assertTrue(prov("2026-10-21", thu_morning)["is_confirmed"])
        self.assertFalse(prov("2026-10-22", datetime(2026, 10, 22, 15, 0, tzinfo=et))["is_confirmed"])
        self.assertTrue(prov("2026-10-22", datetime(2026, 10, 22, 16, 20, tzinfo=et))["is_confirmed"])
        # Black Friday half-day closes at 13:00 ET.
        self.assertTrue(prov("2026-11-27", datetime(2026, 11, 27, 13, 20, tzinfo=et))["is_confirmed"])


class TestKisDailyBarsIdentity(unittest.TestCase):

    def _broker(self):
        from al_sangmoo.infrastructure.brokers.kis_broker import KISBrokerAdapter
        b = KISBrokerAdapter(app_key="k", app_secret="s", account_no="12345678", mode="vps")
        b.authenticate = lambda *a, **k: True
        b._quote_exchanges = lambda sym: ["NYS"]
        return b

    @staticmethod
    def _bars(n=80, start_close=95.0):
        from datetime import date, timedelta
        d0 = date(2026, 5, 1)
        return [
            {"xymd": (d0 + timedelta(days=i)).strftime("%Y%m%d"), "clos": f"{start_close + i * 0.1:.2f}",
             "open": "95", "high": "99", "low": "94", "tvol": "1000"}
            for i in range(n)
        ]

    def test_response_for_another_symbol_is_rejected(self):
        b = self._broker()
        b._kis_get_json = lambda *a, **k: {"output1": {"rsym": "DNYSHWM"}, "output2": self._bars()}
        self.assertIsNone(b.get_daily_ohlcv("CAT", min_bars=60))

    def test_identical_series_for_two_symbols_is_rejected(self):
        b = self._broker()
        b._kis_get_json = lambda *a, **k: {"output2": self._bars()}
        self.assertIsNotNone(b.get_daily_ohlcv("CAT", min_bars=60))
        self.assertIsNone(b.get_daily_ohlcv("HWM", min_bars=60))
        self.assertIsNotNone(b.get_daily_ohlcv("CAT", min_bars=60), "same symbol again is fine")


class TestDeleverageDuringPendingSatelliteBuy(_TempDbMixin, unittest.TestCase):

    def setUp(self):
        from al_sangmoo.domain.risk.cash_proxy import default_cash_proxy_sleeve
        self._setup_db("test_delever.db")
        default_cash_proxy_sleeve.reset()
        self.portfolio = {
            "holdings": [
                {"id": 1, "ticker": "QLD", "quantity": 10.0, "buy_price": 85.0, "current_price": 90.0},
                {"id": 2, "ticker": "QQQ", "quantity": 4.0, "buy_price": 590.0, "current_price": 600.0},
            ],
            "total_equity_usd": 6000.0,
            "cash_usd": 2700.0,
            "free_cash_usd": 2700.0,
        }

    def tearDown(self):
        from al_sangmoo.domain.risk.cash_proxy import default_cash_proxy_sleeve
        default_cash_proxy_sleeve.reset()
        self._teardown_db()

    def _align(self):
        from al_sangmoo.domain.risk.portfolio_guardian import PortfolioGuardian
        guardian = PortfolioGuardian()
        guardian.is_enabled = True
        guardian.last_sleeve_align_time = 0.0
        base = "al_sangmoo.domain.risk.portfolio_guardian"
        with patch(f"{base}.get_live_portfolio", return_value=self.portfolio), \
             patch.object(guardian, "_current_leverage_mode", return_value=False), \
             patch.object(guardian, "_fetch_etf_price", side_effect=lambda t: 600.0 if t == "QQQ" else 90.0), \
             patch(f"{base}.fetch_spy_trend_regime", return_value={"is_bull_regime": True}), \
             patch(f"{base}.default_kis_broker.is_configured", return_value=False), \
             patch(f"{base}.claim_proxy_order_intent", return_value=True) as claim:
            result = guardian._align_cash_proxy_sleeve()
        return result, claim

    def test_pending_satellite_buy_still_allows_qld_deleverage_only(self):
        persistence.claim_satellite_order_intent(
            ticker="NVDA", side="BUY", quantity=5, price=200.0, owner="AUTOPILOT", client_order_id="CID000000001",
        )
        persistence.mark_satellite_order_submitted("NVDA", "BUY", order_id="OD1", client_order_id="CID000000001")
        _, claim = self._align()
        claimed = [(c.kwargs["ticker"], c.kwargs["side"]) for c in claim.call_args_list]
        self.assertIn(("QLD", "SELL"), claimed, "QLD deleverage must not wait for the satellite fill")
        self.assertTrue(all(side == "SELL" for _, side in claimed), "no cash-consuming re-park while entry pending")

    def test_autopilot_freeing_cash_keeps_guardian_out(self):
        from al_sangmoo.domain.risk.cash_proxy import default_cash_proxy_sleeve
        default_cash_proxy_sleeve.acquire_authority("AUTOPILOT_ENTRY")
        result, claim = self._align()
        self.assertEqual(result, [])
        claim.assert_not_called()


def _http(status=200, body=None, headers=None, text=""):
    from unittest.mock import MagicMock
    res = MagicMock()
    res.status_code = status
    res.json.return_value = body if body is not None else {}
    res.headers = dict(headers or {})
    res.text = text
    return res


class TestKisTokenBackoffAndCompleteness(_TempDbMixin, unittest.TestCase):

    def setUp(self):
        from al_sangmoo.infrastructure.brokers.kis_broker import KISBrokerAdapter
        self._setup_db("test_kis_paging.db")
        self.broker = KISBrokerAdapter(app_key="k", app_secret="s", account_no="12345678", mode="vps")
        self.broker._limiter.acquire = lambda *a, **k: None

    def tearDown(self):
        self._teardown_db()

    def test_failed_token_issue_is_not_retried_immediately(self):
        b = self.broker
        with patch.object(b, "_load_cached_token"), \
             patch("al_sangmoo.infrastructure.brokers.kis_broker.requests.post",
                   return_value=_http(500, text="gateway error")) as post:
            self.assertFalse(b.authenticate())
            self.assertFalse(b.authenticate())
            self.assertFalse(b.authenticate())
        self.assertEqual(post.call_count, 1, "token issue must back off after a failure")

    def test_egw00133_reuses_token_cached_by_another_process(self):
        b = self.broker

        def other_process_cached(*_a, **_k):
            if load.call_count >= 2:  # the re-read after EGW00133
                b.token, b.token_expiry = "SHARED_TOKEN", time.time() + 3600

        with patch.object(b, "_load_cached_token", side_effect=other_process_cached) as load, \
             patch("al_sangmoo.infrastructure.brokers.kis_broker.requests.post",
                   return_value=_http(403, text='{"error_code":"EGW00133"}')):
            self.assertTrue(b.authenticate())
        self.assertEqual(b.token, "SHARED_TOKEN")

    def _with_token(self):
        self.broker.token, self.broker.token_expiry = "T", time.time() + 3600

    def test_day_book_incomplete_when_fills_query_fails(self):
        self._with_token()
        ok = _http(200, {"rt_cd": "0", "output": []})
        failed = _http(500, {"rt_cd": "1", "msg1": "ccnl down"})
        with patch("al_sangmoo.infrastructure.brokers.kis_broker.requests.get", side_effect=[ok, failed]):
            state = self.broker.get_overseas_order_state(ticker="NVDA", client_order_id="CID000000001")
        self.assertEqual(state["status"], "UNKNOWN", "a missing fills book must not yield NOT_FOUND")
        self.assertFalse(state["query_complete"])

    def test_day_book_incomplete_when_more_pages(self):
        self._with_token()
        page = _http(200, {"rt_cd": "0", "output": []}, headers={"tr_cont": "M"})
        last = _http(200, {"rt_cd": "0", "output": []}, headers={"tr_cont": "D"})
        with patch("al_sangmoo.infrastructure.brokers.kis_broker.requests.get", side_effect=[page, last]):
            state = self.broker.get_overseas_order_state(ticker="NVDA", client_order_id="CID000000001")
        self.assertFalse(state["query_complete"])

    def test_balance_with_more_pages_is_not_a_complete_snapshot(self):
        self._with_token()
        body = {
            "rt_cd": "0",
            "output1": [{"ovrs_pdno": "DELL", "ovrs_cblc_qty": "4", "pchs_avg_pric": "520", "now_pric2": "550"}],
            "output2": {"tot_evlu_amt": "2200", "evlu_amt_smtl_amt": "2200", "frcr_dncl_amt_2": "100"},
        }
        pages = [_http(200, body, headers={"tr_cont": "M"}), _http(200, body), _http(200, body)]
        with patch("al_sangmoo.infrastructure.brokers.kis_broker.requests.get", side_effect=pages), \
             patch("al_sangmoo.infrastructure.brokers.kis_broker.time.sleep"), \
             patch.object(self.broker, "get_purchasable_amount", return_value={"status": "error"}):
            res = self.broker.get_overseas_balance()
        self.assertFalse(res["snapshot_complete"])
        self.assertEqual(res["failed_exchanges"][0]["error"], "MORE_PAGES_NOT_FETCHED")
        self.assertTrue(any(h["ticker"] == "DELL" for h in res["holdings"]), "page 1 holdings are kept")


class TestProductionDbGuardTargetsOnlyTheLiveLedger(unittest.TestCase):

    def test_explicit_test_db_is_not_diverted_under_pytest(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            test_db = os.path.join(tmp.name, "explicit_test.db")
            # DB_FILE mirrors AL_SANGMOO_DB_PATH when it was set before import (script suites).
            with patch.dict(os.environ, {"AL_SANGMOO_DB_PATH": test_db}), \
                 patch.object(persistence, "DB_FILE", test_db):
                conn = persistence.get_connection()
                try:
                    path = conn.execute("PRAGMA database_list").fetchone()[2]
                finally:
                    conn.close()
            self.assertEqual(os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(test_db)))
        finally:
            tmp.cleanup()

    def test_live_ledger_is_still_diverted_under_pytest(self):
        from al_sangmoo.core.config import PRODUCTION_DB_FILE
        with patch.dict(os.environ, {"AL_SANGMOO_DB_PATH": str(PRODUCTION_DB_FILE)}):
            conn = persistence.get_connection()
            try:
                path = conn.execute("PRAGMA database_list").fetchone()[2]
            finally:
                conn.close()
        self.assertNotEqual(
            os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(str(PRODUCTION_DB_FILE))),
        )


class TestOrderApiCannotBypassGuardrail(_TempDbMixin, unittest.TestCase):

    BULL_FEED = {"slot_allocation_summary": {"is_bull_regime": True}, "macro": {"is_bull_regime": True}}

    def setUp(self):
        from fastapi.testclient import TestClient
        from server import app
        self._setup_db("test_order_api.db")
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        self._teardown_db()

    def test_explicit_cap_only_tightens(self):
        from al_sangmoo.domain.risk.order_guardrail import resolve_guardrail_max_allocation_pct
        kw = dict(slot_rank=1, is_bull=True, feed_data=self.BULL_FEED, active_holdings=[])
        policy = resolve_guardrail_max_allocation_pct("XOM", **kw)
        self.assertEqual(resolve_guardrail_max_allocation_pct("XOM", explicit_max_pct=2.0, **kw), policy)
        self.assertEqual(resolve_guardrail_max_allocation_pct("XOM", explicit_max_pct=0.10, **kw), 0.10)

    def _order(self, payload, place_order=None):
        base = "al_sangmoo.interfaces.api.routers.broker"
        place = place_order or (lambda **kw: {"status": "submitted", "order_id": "OD1"})
        with patch(f"{base}.default_kis_broker.get_overseas_balance",
                   return_value={"status": "success", "mode": "VIRTUAL_PAPER", "total_equity_usd": 100000.0, "holdings": []}), \
             patch(f"{base}.default_kis_broker.place_order", side_effect=place) as mock_place, \
             patch("al_sangmoo.domain.risk.order_guardrail.load_feed_snapshot", return_value=self.BULL_FEED):
            res = self.client.post("/api/broker/order", json=payload)
        return res, mock_place

    def test_zero_price_is_rejected(self):
        res, place = self._order({"ticker": "XOM", "qty": 5, "price": 0})
        self.assertEqual(res.status_code, 400)
        place.assert_not_called()

    def test_us_market_order_is_rejected(self):
        res, place = self._order({"ticker": "XOM", "qty": 5, "price": 110.0, "order_type": "01"})
        self.assertEqual(res.status_code, 400)
        place.assert_not_called()

    def test_unknown_exchange_is_rejected(self):
        res, place = self._order({"ticker": "XOM", "qty": 5, "price": 110.0, "exchange": "XXXX"})
        self.assertEqual(res.status_code, 422)
        place.assert_not_called()

    def test_fractional_quantity_is_rejected(self):
        res, place = self._order({"ticker": "XOM", "quantity": 1.9, "price": 110.0})
        self.assertEqual(res.status_code, 400)
        place.assert_not_called()

    def test_raised_cap_in_request_does_not_widen_guardrail(self):
        # 400 shares x $110 = $44,000 = 44% of $100k equity: above the slot cap even if the request asks for 200%.
        res, place = self._order({"ticker": "XOM", "qty": 400, "price": 110.0, "max_single_asset_pct": 2.0, "slot_rank": 1})
        self.assertEqual(res.status_code, 400)
        place.assert_not_called()

    def test_valid_order_routes_to_resolved_exchange(self):
        res, place = self._order({"ticker": "XOM", "qty": 5, "price": 110.0})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(place.call_args.kwargs["exchange"], "NYSE")
        self.assertEqual(place.call_args.kwargs["qty"], 5)

    def test_portfolio_buy_rejects_fractional_when_broker_configured(self):
        base = "al_sangmoo.interfaces.api.routers.portfolio"
        with patch(f"{base}.default_kis_broker.is_configured", return_value=True), \
             patch(f"{base}.default_kis_broker.place_order") as place:
            res = self.client.post("/api/portfolio/buy", json={"ticker": "XOM", "buy_price": 110.0, "quantity": 1.9})
        self.assertEqual(res.status_code, 400)
        place.assert_not_called()


class TestManualOrderIntentAndResetGuard(_TempDbMixin, unittest.TestCase):

    BULL_FEED = TestOrderApiCannotBypassGuardrail.BULL_FEED

    def setUp(self):
        from fastapi.testclient import TestClient
        from server import app
        self._setup_db("test_manual_intent.db")
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self):
        self._teardown_db()

    def _post_order(self, place):
        base = "al_sangmoo.interfaces.api.routers.broker"
        with patch(f"{base}.default_kis_broker.is_configured", return_value=True), \
             patch(f"{base}.default_kis_broker.get_overseas_balance",
                   return_value={"status": "success", "mode": "VIRTUAL_PAPER", "total_equity_usd": 100000.0, "holdings": []}), \
             patch(f"{base}.default_kis_broker.place_order", side_effect=place) as mock_place, \
             patch("al_sangmoo.domain.risk.order_guardrail.load_feed_snapshot", return_value=self.BULL_FEED):
            res = self.client.post("/api/broker/order", json={"ticker": "XOM", "qty": 5, "price": 110.0})
        return res, mock_place

    def _buy_intent(self):
        return next(
            (r for r in persistence.get_satellite_order_intents()
             if r["ticker"] == "XOM" and r["side"] == "BUY"),
            None,
        )

    def test_submitted_manual_buy_keeps_intent_and_blocks_duplicate(self):
        def submitted(**kw):
            return {"status": "submitted", "order_id": "OD-M1", "client_order_id": kw["client_order_id"]}

        first, place = self._post_order(submitted)
        self.assertEqual(first.status_code, 200)
        intent = self._buy_intent()
        self.assertIsNotNone(intent)
        self.assertEqual((intent["status"], intent["owner"], intent["order_id"]), ("SUBMITTED", "MANUAL", "OD-M1"))

        second, place2 = self._post_order(submitted)
        self.assertEqual(second.status_code, 409)
        place2.assert_not_called()

    def test_rejected_manual_buy_releases_intent(self):
        res, _ = self._post_order(lambda **kw: {"status": "rejected", "reason": "APBK0013"})
        self.assertIsNone(self._buy_intent())

    def test_exception_mid_post_keeps_intent(self):
        def boom(**kw):
            raise ConnectionError("reset after send")

        res, _ = self._post_order(boom)
        self.assertEqual(res.status_code, 500)
        self.assertEqual(self._buy_intent()["status"], "SUBMITTED")

    def test_reset_refused_when_broker_linked(self):
        persistence.add_portfolio_buy(ticker="XOM", buy_price=100.0, quantity=10.0, buy_date="2026-10-20")
        with patch("al_sangmoo.interfaces.api.routers.portfolio.default_kis_broker.is_configured", return_value=True):
            res = self.client.post("/api/portfolio/reset")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(len(persistence.get_live_portfolio()["holdings"]), 1)


class TestPlaceholderMacroGauges(unittest.TestCase):

    def test_failed_fetch_marks_every_gauge_not_live(self):
        import youtube_stream_scanner
        with patch.object(youtube_stream_scanner.yf, "download", side_effect=RuntimeError("offline")):
            gauges = youtube_stream_scanner.fetch_realtime_macro_gauges()
        self.assertTrue(gauges)
        self.assertTrue(all(g.get("live") is False for g in gauges.values()))

    def test_dashboard_does_not_cache_placeholder_gauges(self):
        import youtube_stream_scanner
        from al_sangmoo.interfaces.api.routers import dashboard
        placeholder = {"vix": {"val": 15.8, "live": False}, "us10y": {"val": 4.69, "live": False}}
        with patch.object(dashboard, "CACHED_MACRO_GAUGES", None), \
             patch.object(dashboard, "LAST_MACRO_TIME", 0.0), \
             patch.object(youtube_stream_scanner, "fetch_realtime_macro_gauges", return_value=placeholder):
            self.assertIsNone(dashboard.get_live_macro_gauges())
            self.assertIsNone(dashboard.CACHED_MACRO_GAUGES)

    def test_placeholder_gauge_never_rescores_msi(self):
        from al_sangmoo.domain.quant.macro import evaluate_macro_stance, reevaluate_macro_climate
        base = evaluate_macro_stance(gauges={"vix": {"val": 16.0}}, transcript="시장", title="시장")
        stale = {"us10y": {"val": 4.69, "live": False}, "vix": {"val": 30.0, "live": True},
                 "wti": {"val": 70.0, "live": True}, "dxy": {"val": 99.0, "live": True}}
        self.assertIsNone(reevaluate_macro_climate(base, stale))

    def test_terminal_has_no_hardcoded_benchmark_prices(self):
        with open(os.path.join(PROJECT_ROOT, "frontend", "js", "ui.js"), encoding="utf-8") as fh:
            src = fh.read()
        for fake in ("760.79", "713.42", "709.76"):
            self.assertNotIn(fake, src)


class TestAuthNotDisabledByDbName(unittest.TestCase):

    def test_configured_key_is_enforced_even_with_test_db_name(self):
        from al_sangmoo.core import auth
        env = {"AL_SANGMOO_API_KEY": "k", "AL_SANGMOO_DB_PATH": "C:/x/test_quant_trades.db", "REQUIRE_AUTH": ""}
        with patch.dict(os.environ, env):
            saved = os.environ.pop("PYTEST_CURRENT_TEST", None)
            try:
                self.assertTrue(auth.auth_is_required())
            finally:
                if saved is not None:
                    os.environ["PYTEST_CURRENT_TEST"] = saved

    def test_configured_key_is_enforced_under_pytest_too(self):
        from al_sangmoo.core import auth
        with patch.dict(os.environ, {"AL_SANGMOO_API_KEY": "k", "REQUIRE_AUTH": ""}):
            self.assertTrue(auth.auth_is_required())

    def test_live_kis_default_still_fail_closed_outside_pytest(self):
        from al_sangmoo.core import auth
        env = {
            "KIS_APP_KEY": "a", "KIS_APP_SECRET": "b", "KIS_CANO": "12345678", "KIS_MODE": "prod",
            "AL_SANGMOO_API_KEY": "", "API_KEY": "", "REQUIRE_AUTH": "",
            "AL_SANGMOO_DB_PATH": "C:/x/test_live.db",
        }
        with patch.dict(os.environ, env):
            saved = os.environ.pop("PYTEST_CURRENT_TEST", None)
            try:
                self.assertTrue(auth.auth_is_required())
            finally:
                if saved is not None:
                    os.environ["PYTEST_CURRENT_TEST"] = saved


if __name__ == "__main__":
    unittest.main()
