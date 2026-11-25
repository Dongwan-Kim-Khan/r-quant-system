# Project: Al-Sangmoo Institutional Quant Trading Platform End-to-End Audit & Remediation

## Architecture
The Al-Sangmoo Quant Trading Platform is an institutional-grade algorithmic swing-trading system built on Python/FastAPI with SQLite WAL mode, asynchronous WebSocket broadcast hubs, Korea Investment & Securities (KIS) OpenAPI integration with Yahoo Finance fallback, and a lightweight trading terminal frontend.

- **Presentation / API Layer**: FastAPI (`server.py`, `al_sangmoo/interfaces/api/routers/`), WebSocket Broadcast Hub (`al_sangmoo/api/hub.py`), Frontend Terminal (`frontend/`).
- **Domain Quant Layer (SSOT)**: Mathematical rolling indicators (`ichimoku.py`), 17-Year Quant Scoring (`scoring.py`), Macro Stance Index 2.0 (`macro.py`), Conviction Ranking (`conviction_engine.py`), Position Sizing & Risk Guardrails (`al_sangmoo/domain/risk/`).
- **Background Autonomous Daemons**: `PortfolioGuardian` (C-2 dual-clock exits: -10% intraday emergency stop, -7% EOD hard stop, +18% ATR trailing stop; QQQ/QLD sleeve alignment), `AutopilotTrader` (previous-EOD signal → next-open satellite entries behind QQQ trend and dual-momentum gates; QQQ/QLD cash proxy parking), `Scanner` (Single-flight universe analysis).
- **Infrastructure Layer**: Unified Database Persistence (`persistence.py`), Atomic File I/O (`atomic_io.py`), Broker Gateways (`kis_broker.py`, `paper_broker.py`).

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | Mutating Route Authentication (SEC-01) | Add API Key validation dependency to all state-mutating endpoints | M1 | Survey |
| 2 | WebSocket Ping Frame JSON Parsing (SEC-02) | Add missing `import json` to `server.py` for ping keepalive | M1 | Survey |
| 3 | WebSocket CSWSH Origin Guard (SEC-03) | Enforce strict origin validation for WebSocket connections | M1 | Survey |
| 4 | Atomic Token Cache Persistence (SEC-04) | Use `atomic_save_json` for `.kis_token_*.json` persistence | M1 | Survey |
| 5 | Shared Global Order Mutex (BRK-01) | Unify and extend `ORDER_MUTEX` scope across `broker.py` & `portfolio.py` | M2 | Survey |
| 6 | Non-blocking Broker Async Offloading (BRK-02) | Wrap synchronous broker TR and HTTP requests in `asyncio.to_thread` | M2 | Survey |
| 7 | Broker Network Timeout Guard (BRK-03) | Protect against duplicate fills during timeout retries | M2 | Survey |
| 8 | Execution Log Audit Synchronization (SYNC-01) | Add `record_execution_log` to manual buy/sell endpoints | M3 | Survey |
| 9 | Trade History Record on Position Close (SYNC-02) | Insert closed trades into `trade_history` in `persistence.py` | M3 | Survey |
| 10 | Frontend WebSocket Event Optimization (SYNC-03) | Prevent redundant full HTTP dashboard re-fetch on WS events | M3 | Survey |
| 11 | Chart Race Condition Protection (SYNC-04) | Guard against stale ticker updates on asynchronous chart fetch | M3 | Survey |
| 12 | SQLite Concurrency & Test Isolation (DB-01) | Ensure WAL mode transaction atomicity and Windows test cleanup | M4 | Survey |
| 13 | Hard Stop-Loss SSOT Calibration (QUANT-01) | Align all -3.0% legacy stop-loss references to institutional -4.0% (`0.96`). **Superseded by C-2** (-7% EOD / -10% intraday; see Quant SSOT Rules) | M5 | Survey |
| 14 | Deduplication & Dead Code Removal (CLEAN-01) | Deduplicate constants, atomic IO, chart router lines, and research test names | M5 | Survey |
| 15 | E2E Automated Test Suite & Regression (VERIF-01) | 100% pass across all Phase 5 test suites with zero regression | M6 | Survey |

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Security & Credential Protection | Fix SEC-01, SEC-02, SEC-03, SEC-04 in `server.py`, `routers/`, `kis_broker.py` | None | PLANNED |
| M2 | API & Broker Gateway Resilience | Fix BRK-01, BRK-02, BRK-03 in `broker.py`, `portfolio.py`, `kis_broker.py`, `order_guardrail.py` | M1 | PLANNED |
| M3 | Backend-Frontend Synchronicity | Fix SYNC-01, SYNC-02, SYNC-03, SYNC-04 in `portfolio.py`, `persistence.py`, `websocket.js`, `chart.js` | M1, M2 | PLANNED |
| M4 | Server Stability & Concurrency | Fix DB-01, ensure lifespan and SQLite WAL concurrency safety | M2 | PLANNED |
| M5 | Quant SSOT & Code Cleanliness | Fix QUANT-01, CLEAN-01 across `reconciliation.py`, `macro_guardrail.py`, `persistence.py`, `paper_broker.py`, `position_sizer.py`, `al_sangmoo_daily_bot.py`, `charts.py`, `youtube_stream_scanner.py`, `generate_dashboard_feed.py`, research test files | M3, M4 | PLANNED |
| M6 | Final Verification & Hardening | Run all Phase 5 test suites (`test_phase5_1` to `5_4`, `test_autopilot.py`, adversarial suites), ensure 100% pass | M1, M2, M3, M4, M5 | PLANNED |

## Interface Contracts
### Mutating Endpoints Authentication
- Header: `X-API-Key: <token>` (or optional when `REQUIRE_AUTH=False`, mandatory when configured).
- State-changing requests from a foreign `Origin` are rejected (403) and requests with an unknown `Host` are rejected (400). Extra host names (e.g. a LAN alias) are allowed via `AL_SANGMOO_ALLOWED_HOSTS`.

### Order Execution Mutex (`ORDER_MUTEX`)
- Location: `al_sangmoo.domain.risk.order_guardrail.ORDER_MUTEX`
- Usage: `async with ORDER_MUTEX:` encompasses pre-trade guardrail checks, broker gateway placement, and SQLite persistence. Held by the Guardian pass, the Autopilot cycle, and the manual order/sync routes.

### Quant SSOT Rules (C-2 constitution)
Source of truth: `al_sangmoo/core/constants.py` (rationale: `docs/handoffs/HANDOFF_ANTIGRAVITY_C2_VERDICT.md`).

- **Exits** (`PortfolioGuardian`, dual clock):
  - Intraday emergency stop: -10.0% (`EMERGENCY_STOP_LOSS_PCT`, `entry * 0.90`), checked during regular hours.
  - EOD hard stop: -7.0% (`EOD_STOP_LOSS_PCT` = `STOP_LOSS_PCT`, `entry * 0.93`), evaluated on close/last in the 15:50-16:00 ET window (12:50-13:00 ET on half-days).
  - Trailing stop: arms at +18.0% peak gain (`TAKE_PROFIT_PCT`, `entry * 1.18`); floor = max(Kijun-26, peak - 3.0 x ATR(14)) (`ATR_MULTIPLIER`), uncapped.
  - Standalone Kijun breakdown exit is disabled (`STANDALONE_KIJUN_EXIT_ENABLED = False`); the +8% partial TP (`PARTIAL_TP_PCT`) is display-only.
  - Any satellite exit starts a 24h ticker re-entry cooldown and a same-session entry lockout; proceeds re-park into QQQ.
- **Capital Allocation**: slot weights are NAV fractions bought in integer shares. Bull: 34/33/33 (`SLOT_WEIGHTS_BULL`, max 3 slots); bear: 25/25 (`SLOT_WEIGHTS_BEAR`, max 2 slots). $7,500 (10M KRW, `DEFAULT_BASE_ACCOUNT_USD`) is the baseline initial capital, not a per-slot amount.
- **Pre-trade Caps**: single-asset cap = slot target + 5% buffer (bull 39/38/38%, bear 30/30%); QQQ up to 100% and QLD / leverage mode up to 150% of NAV. A caller-supplied cap can only tighten these.
- **Regime**: bull (3 slots) when SPY ≥ 200-day SMA; if SPY data is unavailable, bull only when MSI < 50.
- **Satellite Entry** (`AutopilotTrader`): only the previous NYSE session's confirmed EOD signal, entered 09:30-10:00 ET once per trading day (NYSE holidays per `market_time.us_market_holidays`). Gates: QQQ ≥ 20-day SMA (trend), ticker Composite RS > QQQ Composite RS (dual momentum; Composite RS = 0.40·RS21 + 0.35·RS63 + 0.25·RS126), price ≥ Kijun-26, conviction or bull score ≥ 60 (or sizing-eligible), not in cooldown.
- **Cash Proxy**: idle NAV is parked in QQQ (1.0x core); a QLD mix up to 1.5x gross is allowed only while SPY ≥ SMA200 and VIX < 20, otherwise the sleeve returns to 1.0x immediately.
- **Macro (MSI 2.0)**: a **risk index** (0-100, higher = more danger) → ACTIVE_BUY (<30), SELECTIVE_BUY (30-50), DEFENSE_HOLD (50-75), CASH_EXIT (>=75). MSI feeds conviction (100 - MSI), macro tailwind sectors and the regime fallback; under C-2 it does **not** gate pre-trade entries (the CASH_EXIT buy block was removed by design).

## Code Layout
- `server.py`: FastAPI application entry point, lifespan, middleware, WebSocket route.
- `al_sangmoo/interfaces/api/routers/`: API routers (`broker.py`, `portfolio.py`, `autopilot.py`, `charts.py`, `dashboard.py`, `guardian.py`, `scanner.py`).
- `al_sangmoo/domain/quant/`: Pure quantitative logic (`ichimoku.py`, `scoring.py`, `macro.py`, `conviction_engine.py`).
- `al_sangmoo/domain/risk/`: Risk management (`order_guardrail.py`, `portfolio_guardian.py`, `autopilot_trader.py`, `macro_guardrail.py`, `position_sizer.py`).
- `al_sangmoo/domain/reconciliation.py`: Daily broker-to-local portfolio reconciliation.
- `al_sangmoo/infrastructure/`: Persistence (`persistence.py`, `atomic_io.py`), Brokers (`kis_broker.py`, `paper_broker.py`).
- `frontend/`: UI assets (`index.html`, `js/ui.js`, `js/api.js`, `js/websocket.js`, `js/chart.js`).
- `tools_and_tests/`: Test suites (`test_phase5_1_security.py`, `test_phase5_2_concurrency.py`, `test_phase5_3_ssot_quant.py`, `test_phase5_4_kis_modular.py`).
