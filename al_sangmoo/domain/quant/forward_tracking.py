"""
Forward track record of the daily recommendations (statistics only, never an order input).

Every recommendation is a long position opened at the signal session's close. It is
replayed over the completed daily bars that follow, one session at a time, under the
exit decision the live Guardian applies (trailing_stop.evaluate_guardian_exit), so the
record shows what the C-2 rules would have realised:

  * intraday emergency stop when a session's low reaches the -10% line,
  * EOD stop when a session closes at or below -7%,
  * after a +18% peak, exit on a close below the trailing floor,
  * otherwise the position expires after TRACKING_MAX_SESSIONS sessions.

The replay always starts from the recommendation itself: running it again gives the
same answer, and a day on which nothing ran is caught up by the next run.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import pandas as pd

from al_sangmoo.core.constants import (
    EMERGENCY_STOP_PCT,
    EOD_HARD_STOP_PCT,
    derive_emergency_stop_price,
    derive_eod_stop_price,
)
from al_sangmoo.domain.risk.trailing_stop import evaluate_guardian_exit

# 13 weeks of sessions: the 3-month swing horizon of a recommendation.
TRACKING_MAX_SESSIONS = 65

STATUS_OPEN = "OPEN"
STATUS_STOP = "CLOSED_STOP"
STATUS_PROFIT = "CLOSED_PROFIT"
STATUS_EXPIRED = "CLOSED_EXPIRED"

# Legacy short ideas. Nothing creates them any more and they are never replayed.
SHORT_TYPES = frozenset({"BEAR"})

_STOP_ACTIONS = frozenset({"AUTO_EMERGENCY_STOP", "AUTO_STOP_LOSS", "AUTO_KIJUN_EXIT"})


def _positive(value: Any) -> float:
    """value as a positive float; 0.0 for missing, NaN or non-positive input."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0  # NaN > 0 is False


def bars_since(bars: pd.DataFrame, rec_date: str) -> pd.DataFrame:
    """Priced bars dated on or after the recommendation date, oldest first, indexed by day."""
    index = pd.DatetimeIndex(bars.index)
    if index.tz is not None:
        index = index.tz_localize(None)
    days = index.normalize()
    keep = (days >= pd.Timestamp(rec_date)) & (bars["Close"].map(_positive) > 0).to_numpy()
    out = bars[keep].copy()
    out.index = days[keep]
    return out.sort_index()


def _split_factor(after: pd.DataFrame) -> float:
    """
    Shares now held per share recommended. Yahoo quotes the whole series in today's
    share units, so a split after the recommendation rescales the recorded entry price.
    """
    if "Stock Splits" not in after.columns:
        return 1.0
    factor = 1.0
    for ratio in after["Stock Splits"]:
        ratio = _positive(ratio)
        if ratio > 0:
            factor *= ratio
    return factor


def _outcome(status: str, price: float, pnl_pct: float, max_gain_pct: float,
             sessions: int, advice: str, exit_date: Optional[str] = None) -> Dict[str, Any]:
    return {
        "status": status,
        "current_price": round(price, 4),
        "pnl_pct": round(pnl_pct, 4),
        "max_gain_pct": round(max(max_gain_pct, 0.0), 4),
        "days_active": sessions,
        "exit_advice": advice,
        "exit_date": exit_date,
    }


def replay_recommendation(
    rec_date: str,
    entry_price: float,
    bars: Optional[pd.DataFrame],
    max_sessions: int = TRACKING_MAX_SESSIONS,
) -> Optional[Dict[str, Any]]:
    """
    Walk one recommendation through the sessions on or after `rec_date`.

    `rec_date` is the first session after the signal (the entry session), `entry_price`
    the signal session's close. `bars` are completed daily bars carrying Kijun / ATR14;
    the caller must already have dropped a still-forming bar.

    Returns the row's tracking fields plus `exit_date`, or None when no completed
    session has followed the recommendation yet. `days_active` counts sessions.
    """
    entry = _positive(entry_price)
    if entry <= 0 or bars is None or bars.empty or "Close" not in bars.columns:
        return None
    after = bars_since(bars, rec_date)
    if after.empty:
        return None

    basis = entry / _split_factor(after)
    emergency_price = derive_emergency_stop_price(basis)
    eod_stop_price = derive_eod_stop_price(basis)
    peak = basis
    max_gain = 0.0
    close = basis
    pnl = 0.0
    sessions = 0
    decision: Dict[str, Any] = {}

    for sessions, (day, bar) in enumerate(after.iterrows(), start=1):
        day_str = day.strftime("%Y-%m-%d")
        close = _positive(bar.get("Close"))

        low = _positive(bar.get("Low")) or close
        if low <= emergency_price:
            # A gap below the line fills at the open, not at the line.
            fill = min(_positive(bar.get("Open")) or emergency_price, emergency_price)
            pnl = (fill / basis - 1.0) * 100.0
            advice = f"장중 비상 손절(-{EMERGENCY_STOP_PCT:.0f}%) 청산 ({pnl:+.1f}%, {day_str})"
            return _outcome(STATUS_STOP, fill, pnl, max_gain, sessions, advice, day_str)

        peak = max(peak, _positive(bar.get("High")), close)
        decision = evaluate_guardian_exit(
            buy_price=basis,
            current_price=close,
            kijun_26=_positive(bar.get("Kijun")),
            atr_14=_positive(bar.get("ATR14")),
            peak_high=peak,
            max_gain_pct=max_gain,
            is_eod_window=True,
        )
        pnl = float(decision["pnl_pct"])
        max_gain = float(decision["max_gain_pct"])
        action = decision.get("action")

        if action in _STOP_ACTIONS:
            advice = f"종가 손절(-{EOD_HARD_STOP_PCT:.0f}%) 청산 ({pnl:+.1f}%, {day_str})"
            return _outcome(STATUS_STOP, close, pnl, max_gain, sessions, advice, day_str)
        if action == "AUTO_TRAILING_TP":
            floor = float(decision.get("trailing_floor") or 0.0)
            advice = f"트레일링 익절 청산 (floor ${floor:,.2f}, {pnl:+.1f}%, {day_str})"
            return _outcome(STATUS_PROFIT, close, pnl, max_gain, sessions, advice, day_str)
        # A winner past the trailing trigger keeps running beyond the horizon.
        if sessions >= max_sessions and not decision.get("trailing_active"):
            advice = f"3개월({max_sessions}거래일) 만기 청산 ({pnl:+.1f}%, {day_str})"
            return _outcome(STATUS_EXPIRED, close, pnl, max_gain, sessions, advice, day_str)

    if decision.get("trailing_active"):
        floor = float(decision.get("trailing_floor") or 0.0)
        advice = f"트레일링 홀딩 (Let Winners Run, floor ${floor:,.2f}, {pnl:+.1f}%)"
    else:
        advice = f"보유 지속 (종가 손절선 ${eod_stop_price:,.2f}, {pnl:+.1f}%)"
    return _outcome(STATUS_OPEN, close, pnl, max_gain, sessions, advice)
