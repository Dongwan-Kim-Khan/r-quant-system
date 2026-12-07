"""
Keeps the recommendation track record in the `trades` table.

The table is display/statistics data (dashboard KPIs, the daily history, streaks);
no trading decision reads it. Two jobs live here:

  * record_confirmed_session: once per session, archive the confirmed EOD feed's
    recommendations under the entry session date.
  * evaluate_recommendations: replay tracked recommendations over the daily bars
    completed since (domain.quant.forward_tracking) and store where each one stands.

Row convention: `date` is the entry session (the first session after the signal) and
`entry_price` the signal session's close, so the bars dated on or after `date` are
exactly the ones that followed the recommendation.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import pandas as pd
import yfinance as yf

from al_sangmoo.core.frames import flatten_price_columns
from al_sangmoo.domain.quant.forward_tracking import (
    SHORT_TYPES,
    STATUS_OPEN,
    replay_recommendation,
)
from al_sangmoo.domain.quant.ichimoku import calculate_ichimoku_indicators
from al_sangmoo.infrastructure import persistence

# Calendar days of history before the recommendation, so Kijun-26 and ATR(14) are settled.
INDICATOR_WARMUP_DAYS = 90

FetchBars = Callable[[str, str], Optional[pd.DataFrame]]


def _log(message: str) -> None:
    print(f"[Recommendation Tracker] {message}", file=sys.stderr, flush=True)


def fetch_daily_bars(ticker: str, start: str) -> Optional[pd.DataFrame]:
    """
    Daily bars from `start` with Kijun / ATR14, or None when Yahoo has nothing.

    Prices are unadjusted, like the Guardian's own snapshot: a recorded entry price
    is a raw close, and a dividend-adjusted series would drift away from it.
    """
    raw = yf.download(ticker, start=start, interval="1d", progress=False, auto_adjust=False, actions=True)
    if raw is None or raw.empty:
        return None
    return calculate_ichimoku_indicators(flatten_price_columns(raw))


def _completed(bars: Optional[pd.DataFrame], through_session: str) -> Optional[pd.DataFrame]:
    """Drop anything after the last completed session (today's still-forming bar)."""
    if bars is None or bars.empty:
        return None
    index = pd.DatetimeIndex(bars.index)
    if index.tz is not None:
        index = index.tz_localize(None)
    return bars[index.normalize() <= pd.Timestamp(through_session)]


def _tracked_rows(only_open: bool) -> List[Dict[str, Any]]:
    persistence.init_database()
    query = "SELECT id, date, ticker, type, entry_price, status FROM trades"
    if only_open:
        query += " WHERE status = ?"
    with persistence.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(query, (STATUS_OPEN,) if only_open else ())
        rows = [dict(row) for row in cursor.fetchall()]
    return [row for row in rows if str(row.get("type") or "").upper() not in SHORT_TYPES]


def _history_start(rows: List[Dict[str, Any]]) -> str:
    earliest = min(date.fromisoformat(str(row["date"])[:10]) for row in rows)
    return (earliest - timedelta(days=INDICATOR_WARMUP_DAYS)).isoformat()


def _store(outcomes: List[tuple]) -> None:
    if not outcomes:
        return
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with persistence.get_connection() as conn:
        conn.cursor().executemany(
            """
            UPDATE trades
               SET current_price = ?, pnl_pct = ?, max_gain_pct = ?, status = ?,
                   days_active = ?, exit_advice = ?, updated_at = ?
             WHERE id = ?
            """,
            [
                (
                    outcome["current_price"], outcome["pnl_pct"], outcome["max_gain_pct"], outcome["status"],
                    outcome["days_active"], outcome["exit_advice"], now_str, row_id,
                )
                for row_id, outcome in outcomes
            ],
        )
        conn.commit()


def evaluate_recommendations(
    through_session: str,
    only_open: bool = True,
    fetch_bars: Optional[FetchBars] = None,
) -> Dict[str, int]:
    """
    Replay tracked recommendations over the bars completed through `through_session`.

    Open rows by default; `only_open=False` rebuilds every row from its entry. One
    ticker failing (no data, a vendor error) leaves its rows as they were and never
    stops the others.
    """
    fetch = fetch_bars or fetch_daily_bars
    rows = _tracked_rows(only_open)
    summary = {"rows": len(rows), "updated": 0, "closed": 0, "waiting": 0, "no_data": 0}

    by_ticker: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_ticker.setdefault(str(row["ticker"]), []).append(row)

    outcomes: List[tuple] = []
    for ticker, ticker_rows in by_ticker.items():
        try:
            bars = _completed(fetch(ticker, _history_start(ticker_rows)), through_session)
        except Exception as exc:
            _log(f"{ticker}: price history failed ({exc}); rows left unchanged.")
            bars = None
        if bars is None or bars.empty:
            summary["no_data"] += len(ticker_rows)
            continue
        for row in ticker_rows:
            try:
                outcome = replay_recommendation(str(row["date"])[:10], row["entry_price"], bars)
            except Exception as exc:
                _log(f"{ticker} {row['date']}: replay failed ({exc}); row left unchanged.")
                summary["no_data"] += 1
                continue
            if outcome is None:
                summary["waiting"] += 1  # no completed session after the recommendation yet
                continue
            outcomes.append((row["id"], outcome))
            summary["updated"] += 1
            if outcome["status"] != STATUS_OPEN:
                summary["closed"] += 1

    _store(outcomes)
    return summary


def session_recorded(session_date: str) -> bool:
    """True once a session's recommendations (or, on a day without picks, its macro row) are stored."""
    persistence.init_database()
    with persistence.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM trades WHERE date = ? LIMIT 1", (session_date,))
        if cursor.fetchone():
            return True
        cursor.execute("SELECT 1 FROM macro_history WHERE date = ? LIMIT 1", (session_date,))
        return cursor.fetchone() is not None


def _price(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


def _picks(feed: Dict[str, Any], *keys: str) -> List[Dict[str, Any]]:
    """
    The first non-empty pick list among `keys`, reduced to what the archive stores.
    Entries without a ticker or a price are dropped: one of them would fail the whole batch.
    """
    for key in keys:
        value = feed.get(key)
        if not isinstance(value, list) or not value:
            continue
        picks = []
        for item in value:
            if not isinstance(item, dict) or not item.get("ticker") or not _price(item.get("price")):
                continue
            pick = {"ticker": str(item["ticker"]), "price": _price(item.get("price"))}
            for level in ("target_price", "stop_price"):
                if _price(item.get(level)):
                    pick[level] = _price(item.get(level))
            picks.append(pick)
        return picks
    return []


def record_confirmed_session(
    feed: Dict[str, Any],
    entry_session_date: str,
    signal_session_date: str,
    fetch_bars: Optional[FetchBars] = None,
) -> Dict[str, Any]:
    """
    Bring the track record up to a confirmed EOD feed.

    Open recommendations are replayed through the completed signal session, then the
    feed's own picks are archived under the entry session date. The archive runs once
    per session: a second call must not reset rows that are already being tracked.
    """
    summary: Dict[str, Any] = {
        "entry_session_date": entry_session_date,
        "signal_session_date": signal_session_date,
        "archived": 0,
        "already_recorded": False,
    }
    summary["evaluation"] = evaluate_recommendations(signal_session_date, fetch_bars=fetch_bars)

    if session_recorded(entry_session_date):
        summary["already_recorded"] = True
        return summary

    summary["archived"] = persistence.archive_daily_recommendations(
        entry_session_date,
        _picks(feed, "tier1", "dual_consensus"),
        _picks(feed, "tier2", "strat1_exclusive"),
        _picks(feed, "tier3", "strat2_exclusive"),
    )
    macro = feed.get("macro") if isinstance(feed.get("macro"), dict) else {}
    climate = macro.get("macro_climate") if isinstance(macro.get("macro_climate"), dict) else {}
    gauges = macro.get("macro_gauges") if isinstance(macro.get("macro_gauges"), dict) else {}
    persistence.save_macro_history_record(entry_session_date, climate, gauges)
    return summary
