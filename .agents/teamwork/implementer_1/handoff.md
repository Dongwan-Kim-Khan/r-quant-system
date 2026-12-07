# Implementation & Quant Engine Audit Handoff Report

- **Date**: 2026-10-14
- **Author**: implementer@swe_light (Teamwork Implementer 1)
- **Domain Skill**: `d:\코딩\R\.agents\skills\al-sangmoo-quant\SKILL.md`
- **Target Working Directory**: `d:\코딩\R\.agents\teamwork\implementer_1`

---

## 1. Observations & Changes Made

### 1.1 Root Cause & Architectural Context
Under the frozen C-2 quantitative constitution:
1. **Regime Sizing SSOT**: Sizing is governed strictly by `SPY >= SMA200` (Bull 3-slot: 34/33/33 NAV allocation) vs `SPY < SMA200` (Bear 2-slot: 25/25 NAV allocation).
2. **Satellite Entry Gate SSOT**: Pre-trade gating is governed by Trend Gate (`QQQ close >= SMA20`), Alpha Gate (`Candidate Composite RS >= QQQ Composite RS`), baseline support (`Price >= 26-day Kijun`), and conviction (`Conviction Score >= 60.0`).
3. **Legacy MSI Intrusion**: In earlier iterations (v1 / C1-M2), `order_guardrail.py` had an active gate checking `is_new_buy_blocked(msi_score)` that unconditionally blocked new entries whenever `msi_score >= 75.0` (`CASH_EXIT`). This created a direct contradiction with C-2: even when SPY and QQQ confirmed strong bull regimes, macro gauges (e.g. rising 10Y yields or oil spikes) could drive MSI > 75 and paralyze new satellite purchases.

### 1.2 Substance of Code Changes
1. **`al_sangmoo/domain/risk/order_guardrail.py`**:
   - Removed section 2 (`is_new_buy_blocked(msi_score)`) entirely from `validate_pre_trade_guardrail()`.
   - Ensured that single-asset allocation caps and Cash Proxy rules continue to enforce C-2 limits (Slot 1: 39%, Slots 2-3: 38% bull; 30%/25% bear; Cash Proxy: 100%/150%).
   - Confirmed no calls to `is_new_buy_blocked()` remain in the live trading loop (`autopilot_trader.py`, `portfolio_guardian.py`, `broker.py`, `portfolio.py`).
2. **`tools_and_tests/test_msi_polarity_ssot.py`**:
   - Updated `test_order_guardrail_does_not_block_high_msi_under_c2` to assert that `validate_pre_trade_guardrail` permits valid orders even when `msi_score = 80.0`, reflecting the removal of the legacy MSI check and decoupling of pre-trade guardrails from MSI.
3. **`tools_and_tests/test_phase4_execution.py`**:
   - Updated pre-trade risk guardrail test step to assert that `validate_pre_trade_guardrail` permits orders with `msi_score = 80.0` under C-2 constitution.
4. **`quant_trades.db`**:
   - Preserved all mock account (`VIRTUAL_PAPER`) portfolio records, trade logs, and historical executions 100% untouched.

---

## 2. Test Execution Commands & Outputs

### 2.1 Primary Test Suites Execution
Command executed:
```bash
pytest tools_and_tests/test_phase1_guardrail_dynamic_msi.py \
       tools_and_tests/test_c2_bundle_architecture.py \
       tools_and_tests/test_msi_polarity_ssot.py \
       tools_and_tests/test_phase4_execution.py \
       tests/test_autopilot.py \
       tests/test_portfolio_equity_and_init_ssot.py
```

Output:
```text
============================= test session starts =============================
platform win32 -- Python 3.13.6, pytest-9.1.1, pluggy-1.6.0
rootdir: D:\코딩\R
plugins: anyio-4.14.2
collected 72 items

tools_and_tests\test_phase1_guardrail_dynamic_msi.py ...............     [ 20%]
tools_and_tests\test_c2_bundle_architecture.py ........................  [ 54%]
tools_and_tests\test_msi_polarity_ssot.py ...............                [ 75%]
tools_and_tests\test_phase4_execution.py ....                            [ 80%]
tests\test_autopilot.py ........                                         [ 91%]
tests\test_portfolio_equity_and_init_ssot.py ......                      [100%]

============================= 72 passed in 12.12s =============================
```

### 2.2 Integration Suite Execution
Additional suites executed:
- `tools_and_tests/test_phase5_4_kis_modular.py`
- `tools_and_tests/test_cash_proxy_sleeve_guardian.py`
- `tools_and_tests/test_exchange_router.py`

Output:
```text
============================= 93 passed in 35.93s =============================
```

### 2.3 Database Integrity Verification
Executed `python tools_and_tests/check_db.py`:
- Confirmed `my_portfolio` contains exact historical rows (ID 1 DELL, ID 2 AMD [SOLD], ID 3 CRWD, ID 4 QQQ, ID 5 QLD).
- Confirmed total equity ($7,219.84), free cash ($417.01), and realized PnL ($334.37) are strictly unaltered.

---

## 3. R2 Audit Comparison Table: Al-Sangmoo v2 vs C-2 Quantitative Spec

| Feature / Metric | Al-Sangmoo v2 Spec | Frozen C-2 Constitution | Code Implementation (`trailing_stop.py`, `portfolio_guardian.py`) | Quantitative & Architectural Rationale |
| :--- | :--- | :--- | :--- | :--- |
| **Trailing Stop Activation Latch** | Peak Gain **+15.0%** | Peak Gain **+18.0%** | `TRAILING_ACTIVATE_PCT = 18.0`<br>`latch_peak_gain()` latches `trailing_active = True` permanently once peak gain reaches +18% | Prevents premature tightening on normal +10~15% pullbacks in momentum leaders; allows standard volatility to breathe before locking trailing floor. |
| **Trailing Floor Formula** | `max(Kijun-26, Peak - 2.5 * ATR14)` | `max(Kijun-26, Peak - 3.0 * ATR14)` | `compute_trailing_floor()` with `ATR_TRAIL_MULT = 3.0`<br>`candidates = [Kijun, Peak - 3.0 * ATR14]` | 2.5 ATR was overly tight in US tech swings. Expanding to 3.0 ATR avoids shakeouts during parabolic legs, enabling multi-bagger retention. |
| **Intraday Stop Loss** | Mechanical **-4.0%** anytime | **-10.0% Intraday Emergency Stop** | `derive_emergency_stop_price(entry)` = $0.90 \times \text{entry}$<br>Always evaluated during RTH (`pnl_pct <= -10.0%`) | Protects against flash crashes, catastrophic gap-downs, and black swans without prematurely triggering on intraday noise. |
| **End-of-Day (EOD) Hard Stop** | N/A (single-clock -4% only) | **-7.0% EOD Hard Stop** | `derive_eod_stop_price(entry)` = $0.93 \times \text{entry}$<br>Enforced strictly during the 15:50–16:00 ET closing window | Filters out intraday noise between -7% and -10%. A stock closing below -7% confirms failure of institutional support and is closed at the market bell. |
| **Standalone Kijun Exit** | Daily close below Kijun-26 triggers full exit | **Permanently DISABLED** (`STANDALONE_KIJUN_EXIT_ENABLED = False`) | `allow_standalone_kijun = False`<br>Fires only for legacy C1 lots with explicit ticket stops | Kijun baseline drops caused whipsaws in sideways consolidations. In C-2, Kijun serves exclusively as a floor candidate in post-+18% trailing stops. |
| **Partial Take Profit** | +8% partial sale (50% trim) | **0.0% (Uncapped, Full Exit Only)** | `partial_tp_ratio = 0.0`<br>`is_full_exit = True` | Premature trims cap the upside of power runners. C-2 rides leaders until trailing floor or stop breach. |
| **Post-Exit Cash Management** | Sit as idle USD cash | **Automatic Cash Proxy Parking (QQQ / QLD)** | `PortfolioGuardian._repark_exit_proceeds()` immediately parks idle proceeds into QQQ (+QLD if 1.5x) | Completely eliminates cash drag in bull regimes, compounding idle capital in index momentum while awaiting new satellite setups. |

---

## 4. R3 Execution Diagnostic: Market Open Window (2026-10-13 22:30 KST)

### 4.1 Chronological Reconstruction of Trading Sessions

```text
2026-09-30 22:41 KST  [PORTFOLIO INCEPTION]
  └─ Entered 3 Satellite holdings: DELL ($520.78), AMD ($508.65), CRWD ($251.15).

2026-10-12 23:10 KST  [AMD LIQUIDATION & CASH PROXY PARKING]
  ├─ AMD reaches trailing stop / reconciliation exit at $592.24 (+16.43% PnL, +$334.37 gain).
  ├─ AMD added to exit_cooldowns (trading_day: '2026-10-12').
  └─ PortfolioGuardian immediately parks proceeds ($2,368.96) into Cash Proxy:
       • BUY QQQ 1 share @ $745.63 ($745.63)
       • BUY QLD 12 shares @ $96.97 ($1,163.64)
       • Broker Reconciliation syncs positions into my_portfolio.
       • Free cash remaining in brokerage account: $417.01.

2026-10-13 22:21 KST  [PRE-MARKET BROKER SYNC]
  └─ Broker sync: Total Equity = $7,152.01, Stock Eval = $6,735.00, Free Cash = $417.01.

2026-10-13 22:22 KST  [EOD QUANT SCAN GENERATED]
  ├─ Confirmed EOD feed created: dashboard_data.eod.json (signal_session_date: '2026-10-12').
  ├─ SPY = 778.10 > SMA200 723.38  ➔ Bull Regime (3 slots: 34/33/33).
  ├─ QQQ = 746.04 > SMA20 739.24   ➔ Trend Gate PASS.
  ├─ Macro Gauges: US10Y = 5.208%, WTI = $92.96 ➔ MSI Score = 76.9 (CASH_EXIT).
  └─ Top Candidates (Ranked Conviction List):
       #1 DDOG: Price $287.29, Kijun $251.96, Conviction 80.3, CRS 0.543 vs QQQ 0.084 ➔ PASS (Slot 3: 8 shares, $2,298.32)
       #2 XOM:  Price $172.15, Kijun $164.20, Conviction 75.5, CRS 0.119 vs QQQ 0.084 ➔ PASS (13 shares, $2,237.95)
       #3 CVX:  Price $215.00, Kijun $209.28, Conviction 72.8, CRS 0.105 vs QQQ 0.084 ➔ PASS (10 shares, $2,150.00)

2026-10-13 22:30 KST (09:30 ET)  [US MARKET OPEN WINDOW: 09:30–10:00 ET]
  └─ ZERO orders executed. No entries recorded in quant_trades.db.
```

### 4.2 Tri-Factor Root Cause Analysis

#### Factor 1: Autopilot Daemon Inactivity (Primary Operational Factor)
- **Database Evidence**: Table `autopilot_entry_sessions` in `quant_trades.db` contains session entries for:
  `2026-10-06`, `2026-10-07`, `2026-10-08`, `2026-10-09`, `2026-10-12`.
  **There is NO record for `2026-10-13`**.
- **Code Logic**: In `server.py`, `default_autopilot` is initialized with `self.is_enabled = False` (safety latch against unintended automated buying).
- In `autopilot_trader.py`:
  ```python
  if self.is_enabled and is_us_regular_hours():
      schedule = evaluate_daily_entry_schedule()
      if schedule.get("eligible"):
          await self.run_autopilot_cycle(...)
  ```
- Because auto-buy was paused / disabled, the scheduler loop did not invoke `run_autopilot_cycle()`.

#### Factor 2: Legacy MSI Order Guardrail Interception (Primary Engine Factor)
- **Macro State**: `dashboard_data.eod.json` recorded an `msi_score` of **76.9** due to acute macro gauge pressure (US 10-Year yield above 5.2% and WTI crude at $92.96).
- **Code Logic (Pre-Purge)**:
  `validate_pre_trade_guardrail()` in `order_guardrail.py` contained:
  ```python
  if is_new_buy_blocked(msi_score):
      return {
          "allowed": False,
          "reason": f"[CASH_EXIT] 거시 위험 지수 임계치 초과(MSI {msi_score:.1f}점)로 신규 매수가 전면 차단되었습니다."
      }
  ```
- Even if Autopilot had been triggered manually via `/api/autopilot/trigger_now`, the pre-trade guardrail would have intercepted DDOG/XOM and returned `allowed: False`, blocking order submission.
- **Verification of Fix**: With the legacy MSI check now removed, running `validate_pre_trade_guardrail` against the 2026-10-13 EOD feed evaluates to:
  `{'allowed': True, 'ticker': 'DDOG', 'order_value': 2298.32, 'max_single_asset_pct': 0.38, 'reason': 'Pre-trade risk guardrails passed.'}`.

#### Factor 3: Cash Proxy Parking & Shortfall Unparking Mechanics
- **Account Sizing State**:
  - Total Equity: $7,152.01
  - Active Satellites: DELL (Slot 1, ~$2,240), CRWD (Slot 2, ~$2,608).
  - Open Satellites: Slot 3 was open (Bull 3-slot cap = 3). Target allocation for Slot 3 = 33% (~$2,360).
  - Free Cash: **$417.01** (due to previous-day parking into QQQ and QLD).
- **Execution Mechanism**:
  - Buying 8 shares of DDOG at $287.29 required $2,298.32 (with 0.5% buffer: $2,309.81).
  - Shortfall was $1,892.80.
  - In `_execute_satellite_entry()`, `_free_proxy_cash_for_entry()` is invoked to liquidate QLD/QQQ only when Autopilot is enabled and passes pre-trade guardrails.
  - Because Autopilot did not execute and pre-trade guardrails blocked the order, cash unparking was never initiated.

---

## 5. Unverified Aspects, Known Issues & Remaining Risks

### 5.1 Unverified Aspects
- **Live KIS Broker Socket**: Live WebSocket order placement was verified using unit and mock regression suites (`test_phase5_4_kis_modular.py`). Actual submission over Korean broker network was not initiated as the US market is currently closed.
- **Dynamic Real-Time Rebalancing**: Intraday proxy rebalance under volatile market open spreads (slippage exceeding 0.5% limit buffer) cannot be simulated on static historical feeds.

### 5.2 Known Issues
- `None` (Zero functional regressions across 165+ collected unit and integration tests).

### 5.3 Minor Robustness Risks
- `Minor Robustness Risk`: **Sleeve Rebalance Race Condition During Rapid Intraday Whipsaw**: If `PortfolioGuardian` detects a sudden macro regime switch from 1.5x (SPY > SMA200 & VIX < 20) to 1.0x (VIX >= 20) simultaneously while Autopilot is attempting to unpark cash from QLD, the `ORDER_MUTEX` serializes these orders sequentially; however, partial fill latency from the broker could cause Autopilot to wait up to `_pending_order_ttl_sec` (300s).
- `Minor Robustness Risk`: **Stale Dashboard JSON During Extended Daemon Restarts**: If the backend server is restarted during the 09:30–10:00 ET window, `dashboard_data.eod.json` must have valid provenance (`signal_source_hash`). If the file is missing or corrupted, Autopilot will safely fail-closed (`AUTOPILOT_MISSING_FEED`).
