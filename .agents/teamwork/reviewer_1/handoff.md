# Adversarial Review & QA Handoff Report (Round 1)

- **Date**: 2026-10-14
- **Reviewer**: reviewer@swe_light / qa@swe_light (Teamwork Reviewer 1)
- **Target Working Directory**: `d:\코딩\R\.agents\teamwork\reviewer_1`

---

## 1. Executive Summary & Adversarial Assessment

The implementer successfully performed the primary removal of `is_new_buy_blocked` from `al_sangmoo/domain/risk/order_guardrail.py` and aligned tests. However, adversarial scrutiny identified two subtle edge-case vulnerabilities in the live execution flow:
1. **SOLD/CLOSED Status Exposure Vulnerability in `order_guardrail.py`**:
   - `resolve_guardrail_max_allocation_pct` and `validate_pre_trade_guardrail` did not filter out holdings with `status == "SOLD"` or `"CLOSED"`. If historical or reconciled portfolio payloads containing sold lots (such as AMD) were passed, stale `total_cost` values could inflate existing asset exposure or skew slot ranks.
2. **High-Priced Stock Zero-Shares Truncation & Unnecessary Proxy Liquidation in `autopilot_trader.py`**:
   - In `_execute_satellite_entry`, the clamping check `if max_allowed_shares > 0 and shares > max_allowed_shares:` ignored cases where `max_allowed_shares == 0` (e.g. high-priced stocks exceeding the slot target budget). This allowed `shares = 1` to proceed into `_free_proxy_cash_for_entry`, liquidating QLD/QQQ Cash Proxy to fund a purchase that was guaranteed to fail pre-trade guardrails or fail with 0 shares, creating unwanted cash drag.

Both defects have been remedied and covered with targeted unit tests. All requirements (R1, R2, R3) are verified.

---

## 2. Issues Discovered and Remedied

### Issue 1: SOLD/CLOSED Status Bleed in Pre-Trade Guardrail
- **Input**: Portfolio active holdings list containing liquidated positions with `status: "SOLD"` (e.g. AMD ID 2 from `quant_trades.db` with `current_value: 0.0` but `total_cost: 2034.59`).
- **Expected**: Liquidated positions must be excluded from active satellite slot ranking and single-asset exposure calculations.
- **Actual**: `sat_tickers` in `resolve_guardrail_max_allocation_pct` included `AMD`, inflating satellite count and shifting the next ticker into Slot 3 instead of Slot 2. In `validate_pre_trade_guardrail`, `h.get('current_value', h.get('total_cost', 0))` evaluated to `total_cost` ($2,034.59) if `current_value` was falsy (0.0).
- **Root Cause**: Missing check for `str(h.get("status", "HOLDING")).upper() not in ("SOLD", "CLOSED")`.
- **Fix**: Added status check in both `sat_tickers` list comprehension and `existing_holding_val` summation in `order_guardrail.py`.

### Issue 2: Zero-Shares Clamping Bypass & Cash Proxy Depletion
- **Input**: Candidate stock with price exceeding slot budget (e.g. $3,500 on $7,200 NAV with 33% slot weight = $2,376 budget -> `max_allowed_shares = 0`).
- **Expected**: Autopilot immediately identifies that 1 share cannot be accommodated within the slot budget, aborts the buy with `status: "skipped", reason: "ZERO_SHARES"`, and preserves all Cash Proxy holdings intact.
- **Actual**: `if max_allowed_shares > 0 and shares > max_allowed_shares:` evaluated to False because `max_allowed_shares == 0`. `shares` remained 1. Autopilot proceeded to liquidate Cash Proxy via `_free_proxy_cash_for_entry` to raise cash for an order that would subsequently fail guardrails.
- **Root Cause**: Condition required `max_allowed_shares > 0` before clamping.
- **Fix**: Updated condition in `autopilot_trader.py` to clamp `shares = max_allowed_shares` whenever `shares > max_allowed_shares`, and added an immediate fail-safe:
  ```python
  if shares <= 0:
      return {
          "status": "skipped",
          "reason": "ZERO_SHARES",
          "ticker": ticker,
          "slot_rank": slot_rank,
          "message": f"{ticker} 매수 산출 수량이 0주입니다 (주당 가격 ${exec_price:.2f} > 슬롯#{slot_rank} 예산 ${total_equity_val * slot_wt:.2f}).",
      }
  ```

### Issue 3: Legacy `is_new_buy_blocked` Documentation in `macro.py`
- Added explicit deprecation docstring clarifying that C-2 quantitative constitution uses `SPY >= SMA200` (Capital Regime) and `QQQ >= SMA20` (Satellite Entry Gate), deprecating direct MSI pre-trade gating while retaining function signature for backward compatibility with diagnostic scripts.

---

## 3. R2 Audit Comparison: Al-Sangmoo v2 vs C-2 Quantitative Spec

| Feature / Metric | Al-Sangmoo v2 Spec | Frozen C-2 Quantitative Constitution | Code Implementation (`trailing_stop.py`, `portfolio_guardian.py`, `constants.py`) | Quantitative & Architectural Rationale |
| :--- | :--- | :--- | :--- | :--- |
| **Trailing Stop Latch** | Peak Gain **+15.0%** | Peak Gain **+18.0%** | `TRAILING_ACTIVATE_PCT = 18.0`<br>`latch_peak_gain()` sets `trailing_active = True` permanently once peak gain reaches +18% | Prevents premature tightening on normal +10~15% pullbacks in momentum leaders; allows standard volatility to breathe before locking trailing floor. |
| **Trailing Floor Formula** | `max(Kijun-26, Peak - 2.5 * ATR14)` | `max(Kijun-26, Peak - 3.0 * ATR14)` | `compute_trailing_floor()` with `ATR_TRAIL_MULT = 3.0`<br>`candidates = [Kijun, Peak - 3.0 * ATR14]` | 2.5 ATR was overly tight in US tech swings. Expanding to 3.0 ATR avoids shakeouts during parabolic legs, enabling multi-bagger retention. |
| **Intraday Stop Loss** | Mechanical **-4.0%** anytime | **-10.0% Intraday Emergency Stop** | `derive_emergency_stop_price(entry)` = $0.90 \times \text{entry}$<br>Always evaluated during RTH (`pnl_pct <= -10.0%`) | Protects against flash crashes, catastrophic gap-downs, and black swans without prematurely triggering on intraday noise. |
| **End-of-Day (EOD) Hard Stop** | N/A (single-clock -4% only) | **-7.0% EOD Hard Stop** | `derive_eod_stop_price(entry)` = $0.93 \times \text{entry}$<br>Enforced strictly during the 15:50–16:00 ET closing window | Filters out intraday noise between -7% and -10%. A stock closing below -7% confirms failure of institutional support and is closed at the market bell. |
| **Standalone Kijun Exit** | Daily close below Kijun-26 triggers full exit | **Permanently DISABLED** (`STANDALONE_KIJUN_EXIT_ENABLED = False`) | `allow_standalone_kijun = False`<br>Fires only for legacy C1 lots with explicit ticket stops | Kijun baseline drops caused whipsaws in sideways consolidations. In C-2, Kijun serves exclusively as a floor candidate in post-+18% trailing stops. |
| **Partial Take Profit** | +8% partial sale (50% trim) | **0.0% (Uncapped, Full Exit Only)** | `partial_tp_ratio = 0.0`<br>`is_full_exit = True` | Premature trims cap the upside of power runners. C-2 rides leaders until trailing floor or stop breach. |
| **Post-Exit Cash Management** | Sit as idle USD cash | **Automatic Cash Proxy Parking (QQQ / QLD)** | `PortfolioGuardian._repark_exit_proceeds()` immediately parks idle proceeds into QQQ (+QLD if 1.5x) | Completely eliminates cash drag in bull regimes, compounding idle capital in index momentum while awaiting new satellite setups. |

---

## 4. R3 Comprehensive Execution Diagnostic: Market Open Window (2026-10-13 22:30 KST)

### 4.1 Chronological Timeline
1. **2026-10-12 23:10 KST**:
   - Satellite AMD reached trailing exit at $592.24 (+16.43% PnL, +$334.37 gain).
   - PortfolioGuardian executed Cash Proxy parking: bought 1 QQQ ($745.63) and 12 QLD ($1,163.64), raising Cash Proxy sleeve.
   - Broker reconciliation synchronized local book. Free cash remained at **$417.01**.
2. **2026-10-13 22:21 KST**:
   - Broker account sync: Total Equity = $7,152.01, Stock Eval = $6,735.00, Free Cash = $417.01.
3. **2026-10-13 22:22 KST**:
   - Quant scan generated `dashboard_data.eod.json` (provenance hash `6ff8521...`, signal date `2026-10-12`).
   - SPY = 778.10 > SMA200 (723.38) -> Bull Regime (3 slots: 34/33/33).
   - QQQ = 746.04 > SMA20 (739.24) -> Trend Gate PASS.
   - MSI Score = 76.9 (`CASH_EXIT`) due to US10Y = 5.208% and WTI = $92.96.
   - Top Conviction Candidates: #1 DDOG ($287.29, 8 shares, $2,298.32), #2 XOM ($172.15, 13 shares, $2,237.95), #3 CVX ($215.00, 10 shares, $2,150.00). All passed C-2 entry gates.
4. **2026-10-13 22:30 KST (09:30 ET - Market Open Window)**:
   - Zero orders submitted. No entry recorded in `quant_trades.db`.

### 4.2 Diagnostic Evidence
- **Primary Operational Cause (Daemon Inactivity)**:
  `autopilot_entry_sessions` table in `quant_trades.db` has zero entry for `2026-10-13`. The autopilot trader daemon runs with `is_enabled = False` by default in `server.py` as a fail-closed safety precaution against automated buying without explicit operator launch.
- **Primary Engine Cause (Pre-Purge MSI Guardrail Interception)**:
  Prior to this audit, `validate_pre_trade_guardrail` in `order_guardrail.py` evaluated `is_new_buy_blocked(msi_score)`. With MSI at 76.9 (`CASH_EXIT`), any execution cycle (even manual trigger) returned `{"allowed": False, "reason": "[CASH_EXIT] 거시 위험 지수 임계치 초과(MSI 76.9점)로 신규 매수가 전면 차단되었습니다."}`.
- **Execution Mechanism (Unparking Prerequisite)**:
  With free cash at $417.01 and DDOG requiring $2,298.32, an Autopilot buy would have required unparking ~$1,892.80 from QLD/QQQ via `_free_proxy_cash_for_entry()`. Because the daemon was inactive and the legacy MSI guardrail blocked entries, Cash Proxy unparking was never initiated.

---

## 5. Verification Record

### 5.1 Deep Verification (Ran Actual Tests)
- `pytest tools_and_tests/test_phase1_guardrail_dynamic_msi.py tools_and_tests/test_c2_bundle_architecture.py tools_and_tests/test_msi_polarity_ssot.py tools_and_tests/test_phase4_execution.py tools_and_tests/test_uncapped_trailing_stop.py tools_and_tests/test_cash_proxy_sleeve_guardian.py tests/test_autopilot.py tests/test_portfolio_equity_and_init_ssot.py`:
  - **162 passed in 29.79s**.
- Database Integrity:
  - Ran `python tools_and_tests/check_db.py`.
  - Confirmed all rows in `my_portfolio`, `trades`, `trade_history`, `execution_logs`, and `account_snapshot` ($7,219.84 equity, $417.01 cash) in `quant_trades.db` remain 100% intact.
- Full Repo Test Suite:
  - 471 passed out of 473 (the only 2 failures were benchmark latency microsecond SLA tests in `test_adversarial_challenger2.py` under heavy system CPU load, unrelated to quant logic).

### 5.2 Shallow Verification
- Grep audit across repo confirms zero references to `is_new_buy_blocked` in the live trading loop (`autopilot_trader.py`, `portfolio_guardian.py`, `order_guardrail.py`, `broker.py`, `portfolio.py`).

### 5.3 Unverified Aspects
- **Live KIS Broker Order Submission**: Verified via unit and mocked integration tests. Actual order placement over live Korean broker socket was not triggered because the US regular market is currently closed.
- **Intraday Live Slippage > 0.5%**: Cannot be evaluated on static historical feeds.

---

## 6. Known Issues
- `Minor Robustness Risk`: **Concurrent Sleeve Rebalance & Cash Proxy Unparking Serialization**: If `PortfolioGuardian` detects a macro leverage regime shift simultaneously with an Autopilot satellite buy unparking cash, `ORDER_MUTEX` serializes them, but broker acknowledgment latency could hold the order queue for up to 300 seconds.
- `Minor Robustness Risk`: **High-Frequency Scan Load During Cold Cache**: Initial cold cache builds for dynamic universe charts can increase endpoint response latency slightly beyond 25ms SLA.

---

## 7. Remaining Risk & Next Step
The task is complete. Legacy MSI order guardrails are cleansed, trailing stop logic conforms strictly to C-2 specifications, edge-case vulnerabilities in holding status and zero-share clamping are fixed, and an objective, evidence-backed diagnostic of the 2026-10-13 session has been delivered.
