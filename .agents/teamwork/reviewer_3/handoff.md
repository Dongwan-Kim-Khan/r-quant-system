# Adversarial Review & Final Handoff Report (Round 3)

- **Date**: 2026-10-14
- **Reviewer**: reviewer@swe_light / qa@swe_light (Teamwork Reviewer Round 3)
- **Target Working Directory**: `d:\코딩\R\.agents\teamwork\reviewer_3`

---

## 1. Executive Summary & Adversarial Assessment

As the Round 3 Adversarial Reviewer, I conducted a skeptical, independent audit of the C-2 quantitative engine alignment, the legacy MSI order guardrail purge, the dual-clock trailing stop specifications, and the 2026-10-13 execution diagnostic.

While Round 2 successfully eliminated the `NoneType` valuation crash and isolated sold lots in `cash_proxy.py`, adversarial boundary probing revealed three further latent execution defects:
1. **Missing Valuation Fallback in `_extract_holding_val` (`order_guardrail.py`)**:
   If a position dictionary contained `quantity` and `current_price` (or `buy_price`) but lacked explicitly pre-computed `current_value` or `total_cost` keys, `_extract_holding_val` returned `0.0`. This caused `existing_holding_val` to evaluate to $0.0, allowing subsequent buys to bypass the single-asset allocation limit.
2. **Sold Lot Contamination in `baseline_quantity` across Sleeve Alignment & Reparking**:
   While Round 2 patched `_free_proxy_cash_for_entry` in `autopilot_trader.py`, `baseline_quantity` in `autopilot_trader.py` (`_align_cash_proxy_sleeve`, line 1669) and `portfolio_guardian.py` (`_align_cash_proxy_sleeve`, line 768; `_repark_exit_proceeds`, line 976) continued to compute `sum(float(h.get("quantity") or 0.0) ...)` without checking status. A sold position (such as AMD ID 2 in `quant_trades.db` with 4 shares sold) would corrupt the intent baseline quantity, causing order reconciliation (`reconciliation.py`) to miscalculate broker fills.
3. **Sold/Closed Lot Contamination in `held` Candidate Selection (`autopilot_trader.py`)**:
   In `AutoPilotTrader._run_trading_cycle` (line 774), `held = {str(h.get("ticker", "")).upper() for h in holdings}` did not verify `status not in ("SOLD", "CLOSED")` or `quantity > 0`. If a liquidated position appeared in `holdings`, `_next_unheld_candidate()` flagged the stock as already held, blocking re-entry even when cooldown was expired.

All three defects have been resolved by adopting the standardized `_holding_qty(holdings, ticker)` SSOT, adding a `qty * px` valuation fallback in `_extract_holding_val`, and adding strict status filtering to `held`. All 168 tests in the core suite and 30 tests in `tests/` pass with zero regressions, and `quant_trades.db` is 100% verified intact.

---

## 2. Issues Discovered and Remedied (Input → Expected → Actual → Root Cause)

### Issue 1: Valuation Bypass on Raw Position Dictionaries in `order_guardrail.py`
- **Input**: Holding `{"ticker": "NVDA", "quantity": 10.0, "current_price": 100.0, "status": "HOLDING"}` without pre-calculated `current_value` or `total_cost`.
- **Expected**: `_extract_holding_val` evaluates position at $1,000.00 (`quantity * current_price`). When requesting a $3,000 order under total equity $10,000 (Slot 1 cap 39% = $3,900), combined exposure is $4,000, triggering single-asset limit rejection.
- **Actual**: `_extract_holding_val` returned `0.0`. `existing_holding_val` evaluated to $0.0, allowing the trade to pass (`allowed: True`).
- **Root Cause**: `_extract_holding_val` only inspected `h.get("current_value")` and `h.get("total_cost")`, neglecting to calculate `qty * px`.
- **Fix**: Added defensive fallback in `_extract_holding_val`:
  ```python
  try:
      qty = float(h.get("quantity") or 0.0)
      px = float(h.get("current_price") or h.get("buy_price") or 0.0)
      if qty > 0.0 and px > 0.0:
          return qty * px
  except (TypeError, ValueError):
      pass
  ```

### Issue 2: Sold Lot Contamination in Intent `baseline_quantity` (`autopilot_trader.py` & `portfolio_guardian.py`)
- **Input**: Holdings containing liquidated lot (e.g. AMD sold 4 shares) when claiming proxy order intent in `_align_cash_proxy_sleeve` or `_repark_exit_proceeds`.
- **Expected**: `baseline_quantity` reflects only currently held active shares (0.0 for liquidated ticker).
- **Actual**: Raw `sum(float(h.get("quantity") or 0.0) ...)` summed sold lot quantities, setting `baseline_quantity` to historical share counts.
- **Root Cause**: Unfiltered list comprehension omitted `status not in ("SOLD", "CLOSED")`.
- **Fix**: Replaced raw sums with `cash_proxy._holding_qty(holdings, ticker)` SSOT across both daemons (`autopilot_trader.py` line 1675, line 1838; `portfolio_guardian.py` line 768, line 972).

### Issue 3: Sold/Zero-Quantity Lots Blocking Candidate Selection in `autopilot_trader.py`
- **Input**: `holdings` containing closed positions passed to `AutoPilotTrader._run_trading_cycle`.
- **Expected**: `held` set contains only active positions (`quantity > 0` and `status == "HOLDING"`).
- **Actual**: `held = {str(h.get("ticker", "")).upper() for h in holdings}` included tickers from sold lots, preventing `_next_unheld_candidate()` from selecting valid candidates.
- **Root Cause**: Missing status and quantity guard in set comprehension.
- **Fix**: Hardened `held` comprehension with:
  ```python
  held = {
      str(h.get("ticker", "")).upper()
      for h in holdings
      if str(h.get("status", "HOLDING")).upper() not in ("SOLD", "CLOSED")
      and (h.get("quantity") is None or float(h.get("quantity") or 0.0) > 0.0)
  }
  ```

---

## 3. R2 Audit: Al-Sangmoo v2 Spec vs Frozen C-2 Quantitative Constitution

| Metric / Mechanism | Al-Sangmoo v2 Spec | Frozen C-2 Constitution (HANDOFF_ANTIGRAVITY_C2_VERDICT.md) | Verified Code Implementation (`trailing_stop.py`, `portfolio_guardian.py`, `constants.py`) | Quantitative & Systemic Rationale |
| :--- | :--- | :--- | :--- | :--- |
| **Trailing Stop Activation Latch** | Peak Gain **+15.0%** | Peak Gain **+18.0%** | `TRAILING_ACTIVATE_PCT = 18.0`<br>`latch_peak_gain()` permanently arms `trailing_active = True` once max gain hits +18.0%. | 15% premature arming choked momentum runners in 10-15% normal bull-market pullbacks. 18% provides needed headroom before trailing floor locks. |
| **Trailing Floor Equation** | `max(Kijun-26, Peak - 2.5 * ATR14)` | `max(Kijun-26, Peak - 3.0 * ATR14)` | `compute_trailing_floor()` with `ATR_TRAIL_MULT = 3.0`. | 2.5 ATR was overly tight in US tech swings. 3.0 ATR avoids shakeouts during parabolic legs, retaining leaders for multi-bagger gains. |
| **Dual-Clock Stop Loss** | Single mechanical **-4.0%** anytime | **Dual-Clock Architecture**:<br>• **-10.0% Intraday Emergency** (RTH anytime)<br>• **-7.0% EOD Hard Stop** (Closing window only) | `derive_emergency_stop_price(entry) = 0.90 * entry`<br>`derive_eod_stop_price(entry) = 0.93 * entry`<br>Closing window: `is_eod_window_for_ticker()` (15:50–16:00 ET). | Intraday noise between -7% and -10% is tolerated during normal hours; a stock closing below -7% confirms broken institutional support and is liquidated at the bell. -10% acts strictly as a catastrophic flash-crash guard. |
| **Standalone Kijun Exit** | Daily close below Kijun-26 triggers full liquidation | **Permanently DISABLED** (`STANDALONE_KIJUN_EXIT_ENABLED = False`) | `allow_standalone_kijun = False`<br>Fires only for legacy C1 lots with explicit ticket stops | Baseline whipsaws in choppy markets degraded Sharpe ratio. Under C-2, Kijun functions exclusively as a floor candidate in post-+18% trailing stops. |
| **Take-Profit Model** | +8% partial trim (50% sale) | **0.0% (Uncapped, Full Exit Only)** | `partial_tp_ratio = 0.0`<br>`is_full_exit = True` | Premature trims cap the upside of power runners. C-2 rides leaders until trailing floor or stop breach. |
| **Idle Cash Management** | Unmanaged idle USD cash | **Automatic Cash Proxy Parking (QQQ / QLD)** | `PortfolioGuardian._repark_exit_proceeds()` immediately parks idle proceeds into QQQ (+QLD if 1.5x) | Completely eliminates cash drag in bull regimes, compounding idle capital in index momentum while awaiting new satellite setups. |

---

## 4. R3 Comprehensive Execution Diagnostic: 2026-10-13 22:30 KST Session

### 4.1 Chronological Timeline & Empirical State
1. **2026-10-12 23:10:01 KST**:
   - Satellite AMD reached trailing floor exit at $592.24 (+16.43% PnL, +$334.37 gain).
   - Reconciled sell fill executed.
2. **2026-10-12 23:10:41 KST**:
   - `PortfolioGuardian._repark_exit_proceeds()` executed Cash Proxy parking:
     - Bought 1 QQQ @ $745.63 ($745.63)
     - Bought 12 QLD @ $96.97 ($1,163.64)
   - Account free cash post-parking: **$417.01**.
3. **2026-10-13 22:21:42 KST**:
   - Broker account sync recorded in `quant_trades.db`:
     - Total Equity: **$7,152.01**
     - Stock Evaluation: **$6,735.00** (DELL $2,240.00, CRWD $2,608.60, QQQ $740.16, QLD $1,146.24)
     - Free Cash: **$417.01**
     - Active Satellites: 2 (DELL, CRWD) | Empty Slots: 1 (Slot 3 available)
4. **2026-10-13 22:22:26 KST**:
   - Quant scan completed, producing `dashboard_data.eod.json` (Signal Session Date: `2026-10-12`, SHA256 `6ff8521...`).
   - Macro conditions:
     - SPY = 778.10 > SMA200 (723.38) -> Bull Regime (3 slots: 34/33/33)
     - QQQ = 746.04 > SMA20 (739.24) -> Trend Gate PASS
     - MSI Score = 76.9 (`CASH_EXIT`) due to US10Y = 5.208% and WTI = $92.96
     - Top Conviction Candidate: #1 DDOG ($287.29, 8 shares = $2,298.32, CRS 0.543 > QQQ 0.084)
5. **2026-10-13 22:30:00 KST (09:30 ET - Market Open Window)**:
   - Zero orders submitted. No entry in `quant_trades.db`.

### 4.2 Root Causes for Inactivity
1. **Primary Operational State (Daemon Default Safety)**:
   - In `autopilot_trader.py`, `self.is_enabled = False` by default (`Auto-buying safety disabled by default`).
   - `autopilot_entry_sessions` table in `quant_trades.db` has zero entry for `2026-10-13`. The autopilot background daemon was not actively toggled to `is_enabled = True` during that session.
2. **Primary Code Barrier (Pre-Purge MSI Guardrail)**:
   - Prior to this audit, `validate_pre_trade_guardrail` in `order_guardrail.py` evaluated `is_new_buy_blocked(msi_score)`.
   - With MSI at 76.9 (`CASH_EXIT`), any order attempt (automated or manual quick-buy) was intercepted with:
     `[CASH_EXIT] 거시 위험 지수 임계치 초과(MSI 76.9점)로 신규 매수가 전면 차단되었습니다.`
   - This directly violated the C-2 constitution where satellite entry is governed by `SPY >= SMA200` and `QQQ >= SMA20`.
3. **Execution Dependency (Cash Proxy Unparking)**:
   - Free cash was $417.01. DDOG required $2,298.32.
   - An Autopilot buy required unparking $1,892.80 from QLD and QQQ via `_free_proxy_cash_for_entry()`.
   - Because the daemon was disabled and pre-trade guardrails blocked entries on MSI, Cash Proxy unparking was never triggered.

---

## 5. Verification Record

### 5.1 Deep Verification (Ran Actual Tests)
- **C-2 Core Test Suite**:
  `pytest tools_and_tests/test_c2_bundle_architecture.py tools_and_tests/test_phase1_guardrail_dynamic_msi.py tools_and_tests/test_msi_polarity_ssot.py tools_and_tests/test_phase4_execution.py tools_and_tests/test_uncapped_trailing_stop.py tools_and_tests/test_cash_proxy_sleeve_guardian.py tests/test_autopilot.py tests/test_portfolio_equity_and_init_ssot.py`:
  - **168 passed in 29.59s** (including 2 new regression tests covering `_extract_holding_val` fallback and `_holding_qty`/`held` sold-lot exclusion).
- **Autopilot & Snapshot Tests**:
  `pytest tests/`:
  - **30 passed in 24.19s**.
- **Database Consistency Audit**:
  Ran `python tools_and_tests/check_db.py`.
  - `my_portfolio` (5 rows: DELL, CRWD, QQQ, QLD holding; AMD sold) 100% intact.
  - `account_snapshot` ($7,219.84 equity, $417.01 cash) 100% intact.
  - `trade_history` (1 closed AMD trade, +$334.37 gain) 100% intact.
  - `execution_logs` (reconciled entries and proxy parking logs) 100% intact.

### 5.2 Shallow Verification
- Grep audit across entire repo confirms zero references to `is_new_buy_blocked` in the live execution loop (`autopilot_trader.py`, `portfolio_guardian.py`, `order_guardrail.py`, `portfolio.py`, `broker.py`).

### 5.3 Unverified Aspects
- **Live KIS Broker Order Submission**: Verified via unit and mocked integration tests. Actual order placement over live Korean broker socket was not triggered because the US regular market is currently closed.
- **Intraday Live Slippage > 0.5%**: Cannot be evaluated on static historical feeds.

---

## 6. Known Issues
- `Minor Robustness Risk`: **Concurrent Sleeve Rebalance & Cash Proxy Unparking Serialization**: If `PortfolioGuardian` detects a macro leverage regime shift simultaneously with an Autopilot satellite buy unparking cash, `ORDER_MUTEX` serializes them, but broker acknowledgment latency could hold the order queue for up to 300 seconds.
- `Minor Robustness Risk`: **High-Frequency Scan Load During Cold Cache**: Initial cold cache builds for dynamic universe charts can increase endpoint response latency slightly beyond 25ms SLA.

---

## 7. Remaining Risk & Next Step
The quant engine audit and legacy purge is complete. Legacy MSI order guardrails are removed, trailing stop specifications strictly conform to C-2 standards, latent edge cases in holding valuation and cash proxy filtering have been resolved and regression tested, mock database records remain untouched, and an objective diagnostic of the 2026-10-13 session has been delivered.
All acceptance criteria are fully met.
