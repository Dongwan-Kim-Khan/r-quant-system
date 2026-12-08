<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="R-Quant System: a personal research project that runs written swing-trading rules for US stocks as code. An illustrative Ichimoku chart marks the entry, the -7% and -10% stops, and a trailing stop that arms at +18%.">
</p>

<p align="center">
  <a href="README.md"><b>English</b></a> · <a href="README.ko.md">한국어</a>
</p>

R-Quant System is a **personal research project**: a Python/FastAPI program that turns one trader's swing-trading rules for US stocks into code. Each day it checks the market regime, ranks stocks by 3-month relative strength and Ichimoku signals, sizes positions in whole shares, and applies fixed stop and trailing-stop rules. A local web terminal shows the result. Orders go to a broker paper (virtual) endpoint unless you change the settings yourself (the code defaults to the paper endpoint).

The rules come from the framework of **Al-Sangmoo (Alex Oh, 알상무)**, a Korean trader who explained it in livestreams. This project is not affiliated with him.

> **Not investment advice.** This is a personal research and learning project. It makes no claim about future returns. Anything you run with real money is your own decision and risk.

![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-green.svg)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL-orange.svg)
![KIS OpenAPI](https://img.shields.io/badge/broker-KIS%20OpenAPI%20(paper%20default)-darkblue.svg)

## What it looks like

<p align="center">
  <img src="./assets/readme/terminal.png" width="100%" alt="Screenshot of the local web terminal: a sector breadth table, an S&P 500 bull-regime panel (SPY above its 200-day SMA), a TER daily chart with Ichimoku lines, and four verdict cards for Kijun, Tenkan, cloud and composite relative strength.">
</p>

A real screenshot of the web terminal in `frontend/` (build of 2026-10-03). Portfolio, order and account panels are cropped out. The file is [`tools_and_tests/dashboard_ter_clicked.png`](tools_and_tests/dashboard_ter_clicked.png).

## How it decides

<p align="center">
  <img src="./assets/readme/pipeline.svg" width="100%" alt="Four stages in order. 1 Regime: bull when SPY is at or above its 200-day SMA, up to 3 slots (34/33/33), otherwise 2 slots (25/25). 2 Entry gates: QQQ at or above its 20-day SMA, price at or above Kijun-26, composite relative strength above QQQ's. 3 Sizing: whole shares per slot, idle cash parked in QQQ. 4 Exits: -10% intraday stop, -7% end-of-day stop, trailing floor armed at +18%.">
</p>

The values above are the current "C-2" rules. The single source of truth is [`al_sangmoo/core/constants.py`](al_sangmoo/core/constants.py), and [`PROJECT.md`](PROJECT.md) lists the full rule set.

- **Regime and sizing.** SPY at or above its 200-day SMA means bull: up to 3 slots of 34/33/33% of the account. Below it, 2 slots of 25/25%. Whole shares only. Idle cash sits in QQQ, and a QLD mix up to 1.5x is allowed only while SPY is above its 200-day SMA and VIX is below 20.
- **Entry** also needs a conviction or bull score of 60 or more and no active re-entry cooldown. The signal comes from the previous session's confirmed close, and the order goes in during the first 30 minutes after the open (09:30-10:00 ET).
- **Exits** run on two clocks. The -10% stop is checked during market hours. The -7% stop is checked on the close. After any exit the ticker is locked out for 24 hours, and the proceeds go back into QQQ.
- **Safety plumbing.** One global async lock (`ORDER_MUTEX`) wraps every order from the guardian, the autopilot and manual routes. State is stored in SQLite (WAL mode). The API can require a key, and WebSocket origins are checked.

## Run it locally

Python 3.11+ and a browser. By default the broker settings point to KIS's paper-trading (virtual) endpoint.

```bash
git clone https://github.com/Dongwan-Kim-Khan/r-quant-system.git
cd r-quant-system
python -m venv venv
source venv/bin/activate        # Windows: .\venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env            # then fill in your own KIS OpenAPI keys
python server.py                # http://localhost:8000
```

On Windows, `run_terminal.bat` does the last step and opens the browser. In `.env`, keep `KIS_MODE=vps` and `KIS_PAPER_TRADING=true` for paper trading. Do not commit `.env`: it is git-ignored, and `.env.example` holds placeholders only. Keep the key, secret and account number out of any screenshot or issue.

Tests (`tests/` and `tools_and_tests/` hold 55 test files):

```bash
pytest tools_and_tests/test_risk_constants_ssot.py -v   # stop and trailing constants
pytest tools_and_tests/test_domain_quant.py -v          # scoring and macro index
pytest tools_and_tests/test_idempotent_kis_order.py -v  # no duplicate orders on retry
```

## What is in the repository

| Path | Contents |
| --- | --- |
| `al_sangmoo/domain/quant/` | Ichimoku math, relative-strength scoring, macro index (MSI 2.0), conviction ranking |
| `al_sangmoo/domain/risk/` | Position sizer, portfolio guardian (stops), autopilot entries, order lock, QQQ cash proxy |
| `al_sangmoo/infrastructure/` | SQLite persistence, KIS and paper brokers |
| `server.py`, `frontend/` | FastAPI app with WebSocket hub, and the browser terminal |
| `research_and_backtests/` | Backtest and audit scripts and reports, SEC Form N-PORT holdings parser |
| `daily_reports/` | HTML briefings written by `al_sangmoo_daily_bot.py` |
| `archive/` | Where the project began: transcripts of 50+ livestreams and the notes distilled from them |
| `docs/` | Design notes and handoff documents |

## Results and limits

- **No performance claim.** The reports in `research_and_backtests/` were written at different stages with different rule versions (some use older stop levels). Read each report's stated rules and period before using its numbers. Backtests are not live results, and none are quoted here.
- **Forward tracker.** After each US close the server records its recommendations and replays their later prices under the exit rules. This is a small out-of-sample record kept in SQLite, not proof of an edge.
- **Scope.** US stocks only, a small universe of about 60 stocks, and a single personal account size ($7,500 baseline in the code).
- **Data and broker.** Orders and quotes go through the Korea Investment & Securities (KIS) OpenAPI, with Yahoo Finance (`yfinance`) as a fallback. Both can change or fail without notice.
- **Housekeeping.** There is no `LICENSE` file in the repository yet, although the project is meant to be MIT-licensed.

<details>
<summary>How the project grew (five phases)</summary>

1. **Distillation.** Transcribed 50+ livestreams and turned the rules into formulas (Ichimoku, 3-month relative strength, macro risk). Raw material is in `archive/`.
2. **Forward tracker.** A daily scan that records each recommendation and replays it under the exit rules. It began as a scheduled GitHub Actions job and now runs inside the server.
3. **Quant and risk modules.** Scoring, macro index and sizing split into separate modules, plus the order lock and SQLite WAL.
4. **Web terminal.** FastAPI, WebSocket updates, KIS OpenAPI broker and the `frontend/` dashboard.
5. **Verification.** SEC Form N-PORT holdings parser, a point-in-time backtester meant to avoid look-ahead bias, and security, concurrency and idempotency tests.

</details>

<details>
<summary>Architecture diagram</summary>

```mermaid
flowchart TD
    UI["Web terminal (frontend/)"] <-->|HTTP / WebSocket| API["FastAPI (server.py)"]
    Bot["Daily briefing bot"] --> Quant
    API --> Quant["Quant domain: Ichimoku, RS, MSI, conviction"]
    Quant --> Risk["Risk: sizer, guardian, autopilot, cash proxy"]
    Risk --> Lock["ORDER_MUTEX"]
    Lock --> Broker["KIS OpenAPI / paper broker"]
    Lock --> DB[("SQLite WAL")]
    Cache["Universe and chart cache (data/)"] -.-> Quant
```

</details>
