"""
AL-SANGMOO QUANT TERMINAL: CASH PROXY SLEEVE SSOT

Single Source of Truth for the QLD/QQQ "cash proxy" sleeve that parks idle cash
between satellite entries. Encodes the anti-whipsaw rules mandated by the
C1-M2 critical patch:

  1. Execution-order SSOT  -> never park cash until the satellite entry search
                              has fully finished (no buy/sell on the same tick).
  2. Sell cooldown         -> a freshly-bought proxy may not be dumped for at
                              least 300s, killing the 20-second buy->sell->buy churn.
  3. Rebalance deadband    -> ignore drift below 3 shares AND below $300 notional.
  4. Slots-full freeze     -> when satellite slots are full, hold existing QQQ/QLD;
                              never LIQUIDATE_PROXY_SLEEVE and never micro-rebalance.
                              Only raise_cash_from_proxy may sell to fund a new slot.
  5. Single authority      -> Guardian and Autopilot cannot both fire proxy orders
                              concurrently (shared mutex + authority token).
"""

import logging
import threading
import time
from functools import wraps
from typing import Any, Dict, List, Optional, Tuple

from al_sangmoo.core.constants import (
    CASH_PROXY_TICKER,
    LEVERAGE_TICKER,
    LEVERAGE_GROSS_TARGET,
    LEVERAGE_VIX_MAX,
    MAX_SLOTS_BEAR,
    MAX_SLOTS_BULL,
)

logger = logging.getLogger(__name__)

PROXY_TICKERS = (CASH_PROXY_TICKER, LEVERAGE_TICKER)

# A proxy bought within this window must not be sold to fund a satellite entry.
PROXY_SELL_COOLDOWN_SEC = 300.0

# Rebalancing noise thresholds: an order fires only when BOTH are exceeded.
REBALANCE_DEADBAND_SHARES = 3
REBALANCE_DEADBAND_USD = 300.0

# Shared mutex so only one daemon issues cash-proxy orders at a time.
PROXY_ORDER_MUTEX = threading.RLock()


def serialized_proxy_orders(func):
    """Serialize proxy plan/read/order/write sequences within this process."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        with PROXY_ORDER_MUTEX:
            return func(*args, **kwargs)
    return wrapper


def is_proxy_ticker(ticker: str) -> bool:
    """True when ``ticker`` is a managed cash-proxy instrument (QLD/QQQ)."""
    t = str(ticker or "").upper().strip()
    return t in {CASH_PROXY_TICKER, LEVERAGE_TICKER}


def satellite_holdings(holdings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Non-proxy (leadership) positions only, excluding sold/closed lots."""
    out = []
    for h in holdings or []:
        ticker = str(h.get("ticker") or "").strip()
        if not ticker or is_proxy_ticker(ticker):
            continue
        if str(h.get("status", "HOLDING")).upper() in ("SOLD", "CLOSED"):
            continue
        if h.get("quantity") is not None and float(h.get("quantity") or 0.0) <= 0.0:
            continue
        out.append(h)
    return out


def proxy_holdings(holdings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        h for h in (holdings or [])
        if is_proxy_ticker(str(h.get("ticker") or ""))
        and str(h.get("status", "HOLDING")).upper() not in ("SOLD", "CLOSED")
        and (h.get("quantity") is None or float(h.get("quantity") or 0.0) > 0.0)
    ]


def idle_nav_usd(
    total_equity_usd: float,
    holdings: List[Dict[str, Any]],
    is_bull: Optional[bool] = None,
    max_slots: Optional[int] = None,
) -> float:
    """NAV not currently allocated to satellite leadership names. Returns 0.0 when slots are full."""
    sats = satellite_holdings(holdings)
    if is_bull is not None or max_slots is not None:
        eff_max_slots = max_slots if max_slots is not None else (MAX_SLOTS_BULL if is_bull else MAX_SLOTS_BEAR)
        if len(sats) >= eff_max_slots:
            return 0.0
    sat_val = 0.0
    for h in sats:
        px = float(h.get("current_price") or h.get("buy_price") or 0.0)
        qty = float(h.get("quantity") or 0.0)
        sat_val += max(0.0, px * qty)
    return max(0.0, float(total_equity_usd or 0.0) - sat_val)


NAV_DIVERGENCE_MAX = 3.0
KRW_FX_MIN = 900.0
KRW_FX_MAX = 2000.0


def holdings_mark_usd(holdings: List[Dict[str, Any]]) -> float:
    """Sum USD notional of lots using price*qty, falling back to current_value/eval_amount."""
    total = 0.0
    for h in holdings or []:
        if not isinstance(h, dict):
            continue
        if str(h.get("status", "HOLDING")).upper() in ("SOLD", "CLOSED"):
            continue
        qty = float(h.get("quantity") or 0.0)
        px = float(h.get("current_price") or h.get("buy_price") or 0.0)
        marked = qty * px if qty > 0 and px > 0 else 0.0
        if marked <= 0:
            marked = float(h.get("current_value") or h.get("eval_amount") or 0.0)
        total += max(0.0, marked)
    return total


def reconcile_overseas_nav(
    holdings_eval: float,
    equity: float,
    cash: float,
    stock_eval: float,
    usd_krw_rate: float = 1380.0,
) -> Dict[str, Any]:
    """
    KIS output2 tot_evlu_amt is sometimes KRW or a whole-account figure that
    dwarfs the actual overseas lots. Keep broker NAV only when it reconciles
    with USD holdings; otherwise fall back to lots + cash.
    """
    h = max(0.0, float(holdings_eval or 0.0))
    eq = max(0.0, float(equity or 0.0))
    cash_v = max(0.0, float(cash or 0.0))
    stock = max(0.0, float(stock_eval or 0.0))
    fx = float(usd_krw_rate or 1380.0) or 1380.0
    source = "BROKER"

    def _krw_to_usd(value: float) -> float:
        if h > 1.0 and value > 0:
            ratio = value / h
            if KRW_FX_MIN <= ratio <= KRW_FX_MAX:
                return value / fx
        return value

    eq = _krw_to_usd(eq)
    stock = _krw_to_usd(stock)
    # `cash` is USD by contract (KIS foreign-currency fields; the KRW deposit is converted
    # at the broker boundary), so it is never re-guessed from its size here.

    implied = h + cash_v
    if h > 1.0:
        if stock > 0:
            stock_ratio = stock / h
            if stock_ratio > NAV_DIVERGENCE_MAX or stock_ratio < (1.0 / NAV_DIVERGENCE_MAX):
                stock = h
                source = "HOLDINGS"
        else:
            stock = h
        if eq > 0:
            eq_ratio = eq / max(implied, h)
            if eq_ratio > NAV_DIVERGENCE_MAX or (implied > 1.0 and implied / eq > NAV_DIVERGENCE_MAX):
                eq = implied
                source = "HOLDINGS"
        else:
            eq = implied
            source = "HOLDINGS"
    elif eq <= 0:
        eq = cash_v
        stock = 0.0
        source = "HOLDINGS" if eq > 0 else "LOCAL"
    elif stock <= 1.0 and cash_v > 0 and (eq / cash_v > NAV_DIVERGENCE_MAX or cash_v / eq > NAV_DIVERGENCE_MAX):
        # All-cash account (no lots, no broker stock value): NAV is the USD cash. A broker
        # equity far off it is a KRW or whole-account figure.
        eq = cash_v
        stock = 0.0
        source = "HOLDINGS"

    return {
        "total_equity_usd": round(eq, 2),
        "cash_available_usd": round(cash_v, 2),
        "stock_eval_usd": round(stock if stock > 0 else h, 2),
        "source": source,
        "sane": source == "BROKER",
    }


def proxy_mix_weights(leverage_mode: bool) -> Tuple[float, float]:
    """
    Residual idle capital mix: (QQQ weight, QLD weight) of idle sleeve.
    1.0x -> 100% QQQ; 1.5x -> mix so gross ≈ 1.5 via QQQ(1x)+QLD(2x).
    Solve: q + l = 1, 1*q + 2*l = 1.5 -> l = 0.5, q = 0.5.
    """
    if leverage_mode:
        return 0.50, 0.50
    return 1.0, 0.0


def proxy_rebalance_action(
    current_qty: float,
    target_qty: float,
    price: float,
    deadband_shares: int = REBALANCE_DEADBAND_SHARES,
    deadband_usd: float = REBALANCE_DEADBAND_USD,
) -> Optional[Dict[str, object]]:
    """
    Decide a proxy rebalance order, applying the deadband.

    Returns ``{"side", "qty", "notional"}`` or ``None`` when the drift is minor
    noise (fewer than ``deadband_shares`` shares OR less than ``deadband_usd``).
    """
    px = float(price or 0.0)
    if px <= 0:
        return None

    delta = float(target_qty or 0.0) - float(current_qty or 0.0)
    qty = int(round(abs(delta)))
    if qty <= 0:
        return None

    notional = qty * px
    cur_q = float(current_qty or 0.0)
    # Suppress minor noise:
    # If opening a position from 0, require notional >= deadband_usd ($300).
    # If adjusting an existing position (drift), require BOTH >= deadband_shares AND >= deadband_usd.
    if cur_q <= 0:
        if notional < float(deadband_usd):
            return None
    else:
        if qty < int(deadband_shares) or notional < float(deadband_usd):
            return None

    side = "BUY" if delta > 0 else "SELL"
    return {"side": side, "qty": qty, "notional": round(notional, 2)}


def should_park_cash(
    satellite_search_done: bool,
    free_cash_usd: float,
    price: float,
    min_notional: float = REBALANCE_DEADBAND_USD,
) -> bool:
    """
    Execution-order SSOT gate for parking idle cash into the proxy.

    Cash is parked ONLY after the satellite entry loop has fully completed and
    only when there is enough idle cash to matter.
    """
    return (
        bool(satellite_search_done)
        and float(free_cash_usd or 0.0) >= float(min_notional)
        and float(price or 0.0) > 0
    )


def build_cash_proxy_plan(
    total_equity_usd: float,
    holdings: List[Dict[str, Any]],
    cash_usd: float = 0.0,
    leverage_mode: bool = False,
    qqq_price: float = 0.0,
    qld_price: float = 0.0,
    is_bull: Optional[bool] = None,
    max_slots: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Plan idle-capital parking into QQQ (+ optional QLD).
    Does not place orders - callers (autopilot / guardian) execute via broker.
    When satellite slots are full, actions is empty (hold existing QQQ/QLD).
    """
    idle = idle_nav_usd(total_equity_usd, holdings, is_bull=is_bull, max_slots=max_slots)
    # Prefer explicit cash when provided; otherwise treat idle sleeve as deployable.
    # When slots are full (idle <= 0), proxy target is 0.
    if (is_bull is not None or max_slots is not None) and idle <= 0.0:
        deployable = 0.0
    else:
        deployable = max(float(cash_usd or 0.0), idle) if cash_usd else idle
    q_w, l_w = proxy_mix_weights(bool(leverage_mode))
    qqq_alloc = deployable * q_w
    qld_alloc = deployable * l_w

    def _shares(alloc: float, px: float) -> int:
        if alloc <= 0 or px <= 0:
            return 0
        return int(alloc // px)
    raw_actions = _proxy_rebalance_actions(
        holdings=holdings,
        qqq_target_shares=_shares(qqq_alloc, float(qqq_price or 0.0)),
        qld_target_shares=_shares(qld_alloc, float(qld_price or 0.0)),
        leverage_mode=bool(leverage_mode),
        qqq_price=float(qqq_price or 0.0),
        qld_price=float(qld_price or 0.0),
        is_bull=is_bull,
        max_slots=max_slots,
    )

    clamped_actions = _clamp_proxy_buy_actions_to_cash(
        actions=raw_actions,
        cash_usd=float(cash_usd or 0.0) if cash_usd is not None else None,
        qqq_price=float(qqq_price or 0.0),
        qld_price=float(qld_price or 0.0),
    )

    return {
        "proxy_ticker": CASH_PROXY_TICKER,
        "leverage_ticker": LEVERAGE_TICKER,
        "leverage_mode": bool(leverage_mode),
        "gross_target": LEVERAGE_GROSS_TARGET if leverage_mode else 1.0,
        "idle_nav_usd": round(idle, 2),
        "deployable_usd": round(deployable, 2),
        "qqq_weight": q_w,
        "qld_weight": l_w,
        "qqq_alloc_usd": round(qqq_alloc, 2),
        "qld_alloc_usd": round(qld_alloc, 2),
        "qqq_shares": _shares(qqq_alloc, float(qqq_price or 0.0)),
        "qld_shares": _shares(qld_alloc, float(qld_price or 0.0)),
        "actions": clamped_actions,
    }


def _clamp_proxy_buy_actions_to_cash(
    actions: List[Dict[str, Any]],
    cash_usd: Optional[float],
    qqq_price: float,
    qld_price: float,
    buffer_factor: float = 1.005,
) -> List[Dict[str, Any]]:
    """
    Ensure the sum of BUY actions does not exceed available cash_usd.
    Protects against broker-side margin / unwanted currency credit borrowing.
    """
    if cash_usd is None:
        return actions

    max_cash = max(0.0, float(cash_usd))
    if max_cash <= 0.0:
        return [a for a in actions if a.get("side") != "BUY"]

    sells = [a for a in actions if a.get("side") == "SELL"]
    buys = [a for a in actions if a.get("side") == "BUY"]
    if not buys:
        return actions

    rem_cash = max_cash
    clamped_buys: List[Dict[str, Any]] = []

    # Priority order: QQQ core anchor first, QLD boost second
    ordered_buys = sorted(
        buys,
        key=lambda x: 0 if str(x.get("ticker") or "").upper() == CASH_PROXY_TICKER else 1,
    )

    for b in ordered_buys:
        ticker = str(b.get("ticker") or "").upper()
        qty = int(b.get("qty") or 0)
        px = float(qqq_price if ticker == CASH_PROXY_TICKER else qld_price)
        if qty <= 0 or px <= 0:
            continue

        unit_cost = round(px * buffer_factor, 2)
        total_cost = qty * unit_cost

        if total_cost <= rem_cash:
            clamped_buys.append(dict(b))
            rem_cash -= total_cost
        else:
            affordable_qty = int(rem_cash // unit_cost)
            if affordable_qty > 0:
                b_copy = dict(b)
                b_copy["qty"] = affordable_qty
                clamped_buys.append(b_copy)
                rem_cash -= (affordable_qty * unit_cost)

    return sells + clamped_buys


def _holding_qty(holdings: List[Dict[str, Any]], ticker: str) -> float:
    t = ticker.upper()
    total = 0.0
    for h in holdings or []:
        if str(h.get("ticker") or "").upper() == t:
            if str(h.get("status", "HOLDING")).upper() in ("SOLD", "CLOSED"):
                continue
            total += float(h.get("quantity") or 0.0)
    return total


def _proxy_rebalance_actions(
    holdings: List[Dict[str, Any]],
    qqq_target_shares: int,
    qld_target_shares: int,
    leverage_mode: bool,
    qqq_price: float = 0.0,
    qld_price: float = 0.0,
    is_bull: Optional[bool] = None,
    max_slots: Optional[int] = None,
) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    cur_q = int(_holding_qty(holdings, CASH_PROXY_TICKER))
    cur_l = int(_holding_qty(holdings, LEVERAGE_TICKER))
    sats = satellite_holdings(holdings)
    slots_full = False
    if is_bull is not None or max_slots is not None:
        eff_max_slots = max_slots if max_slots is not None else (MAX_SLOTS_BULL if is_bull else MAX_SLOTS_BEAR)
        slots_full = len(sats) >= eff_max_slots

    # Full satellite book: hold parked QQQ/QLD until a slot frees.
    # Do not liquidate the sleeve and do not chase leftover-cash 1-share noise.
    if slots_full:
        return []

    # Regime delever (overlay off) is a policy flatten, not a 1-share rebalance.
    if not leverage_mode:
        if cur_l > 0:
            actions.append({
                "ticker": LEVERAGE_TICKER,
                "side": "SELL",
                "qty": cur_l,
                "reason": "DELEVERAGE_TO_1X_QQQ_CORE",
            })
            cur_l = 0
    else:
        act_l = proxy_rebalance_action(
            current_qty=cur_l,
            target_qty=qld_target_shares,
            price=qld_price,
        )
        if act_l:
            actions.append({
                "ticker": LEVERAGE_TICKER,
                "side": act_l["side"],
                "qty": act_l["qty"],
                "reason": "LEVERAGE_BOOST_QLD" if act_l["side"] == "BUY" else "TRIM_QLD_TO_TARGET",
            })

    # Target 0 still goes through the deadband — never dump 1–2 leftover shares.
    act_q = proxy_rebalance_action(
        current_qty=cur_q,
        target_qty=qqq_target_shares,
        price=qqq_price,
    )
    if act_q:
        actions.append({
            "ticker": CASH_PROXY_TICKER,
            "side": act_q["side"],
            "qty": act_q["qty"],
            "reason": "PARK_IDLE_IN_QQQ" if act_q["side"] == "BUY" else "FREE_CASH_FROM_QQQ_FOR_SATELLITE",
        })
    return actions


def raise_cash_from_proxy(
    needed_usd: float,
    holdings: List[Dict[str, Any]],
    qqq_price: float = 0.0,
    qld_price: float = 0.0,
) -> List[Dict[str, Any]]:
    """
    Sell QLD first, then QQQ, to free `needed_usd` for a leadership entry.
    """
    need = max(0.0, float(needed_usd or 0.0))
    if need <= 0:
        return []

    actions: List[Dict[str, Any]] = []
    for ticker, px in ((LEVERAGE_TICKER, qld_price), (CASH_PROXY_TICKER, qqq_price)):
        if need <= 0:
            break
        qty = int(_holding_qty(holdings, ticker))
        price = float(px or 0.0)
        if qty <= 0 or price <= 0:
            continue
        shares_needed = int((need / price) + 0.9999)  # ceil
        sell_qty = min(qty, max(1, shares_needed))
        actions.append({
            "ticker": ticker,
            "side": "SELL",
            "qty": sell_qty,
            "reason": "FREE_CASH_FOR_LEADERSHIP_ENTRY",
            "est_proceeds_usd": round(sell_qty * price, 2),
        })
        need -= sell_qty * price
    return actions


def park_proceeds_after_exit(
    proceeds_usd: float,
    leverage_mode: bool = False,
    qqq_price: float = 0.0,
    qld_price: float = 0.0,
) -> List[Dict[str, Any]]:
    """Immediately redeploy satellite exit proceeds into QQQ (+ QLD if leverage on)."""
    proceeds = max(0.0, float(proceeds_usd or 0.0))
    if proceeds <= 0:
        return []
    q_w, l_w = proxy_mix_weights(leverage_mode)
    actions: List[Dict[str, Any]] = []
    for ticker, weight, px in (
        (CASH_PROXY_TICKER, q_w, qqq_price),
        (LEVERAGE_TICKER, l_w, qld_price),
    ):
        alloc = proceeds * weight
        price = float(px or 0.0)
        if alloc <= 0 or price <= 0:
            continue
        shares = int(alloc // price)
        if shares <= 0:
            continue
        actions.append({
            "ticker": ticker,
            "side": "BUY",
            "qty": shares,
            "reason": "REPARK_EXIT_PROCEEDS_IN_PROXY",
            "alloc_usd": round(shares * price, 2),
        })
    return actions


def resolve_leverage_overlay(
    spy_close: Optional[float],
    spy_sma200: Optional[float],
    vix: Optional[float],
) -> Dict[str, Any]:
    """
    `SPY >= SMA200` AND `VIX < 20` -> 1.5x QLD mix allowed; else 1.0x QQQ core.
    """
    has_spy = (
        spy_close is not None
        and spy_sma200 is not None
        and float(spy_close) > 0
        and float(spy_sma200) > 0
    )
    has_vix = vix is not None and float(vix) > 0
    spy_ok = bool(has_spy and float(spy_close) >= float(spy_sma200))
    vix_ok = bool(has_vix and float(vix) < LEVERAGE_VIX_MAX)
    leverage_on = spy_ok and vix_ok
    return {
        "leverage_mode": leverage_on,
        "qld_allowed": leverage_on,
        "gross_target": LEVERAGE_GROSS_TARGET if leverage_on else 1.0,
        "spy_above_sma200": spy_ok if has_spy else None,
        "vix_below_20": vix_ok if has_vix else None,
        "spy_close": float(spy_close) if has_spy else None,
        "spy_sma200": float(spy_sma200) if has_spy else None,
        "vix": float(vix) if has_vix else None,
        "directive": (
            "1.5x BOOST (QQQ+QLD)" if leverage_on else "1.0x QQQ CORE (delever)"
        ),
    }


# --- Session leverage decision (once per session, at the open) ------------------------
# Live used to re-evaluate the overlay from intraday quotes, which flipped QLD in and out
# as VIX hovered around LEVERAGE_VIX_MAX (2026-10-23: ~25 round trips; 10/30-11/03: a
# buy-at-open / sell-in-the-afternoon round trip a day). Rules now:
#   - one decision per US session, shared by Guardian and Autopilot; later intraday
#     moves do not change it,
#   - SPY vs SMA200 uses the previous trading day's close (as in the C-2 backtest),
#   - VIX uses the session's opening print, the first same-day value the data feed has
#     (no pre-market VIX). Until it prints the last mode is held; if it has not printed
#     by VIX_OPEN_FALLBACK_ET the previous close is used instead,
#   - a missing input keeps the last decided mode (retried on the next call),
#   - the mode is persisted (leverage_overlay_mode) and off-sessions are logged with their
#     inputs (leverage_deleverage_sessions), so a restart reproduces the same decision.
VIX_OPEN_FALLBACK_ET = (9, 45)
_LEVERAGE_LOCK = threading.Lock()
_LEVERAGE_STATE: Dict[str, Any] = {"mode": None, "session": None, "session_mode": None}
_VIX_CLOSE_CACHE: Dict[str, Optional[float]] = {}
_VIX_OPEN_CACHE: Dict[str, float] = {}
_SIZING_EQUITY: Dict[str, float] = {}


def reset_leverage_latch() -> None:
    """Clear the in-process caches (persisted state lives in the database)."""
    with _LEVERAGE_LOCK:
        _LEVERAGE_STATE.update(mode=None, session=None, session_mode=None)
        _VIX_CLOSE_CACHE.clear()
        _VIX_OPEN_CACHE.clear()
        _SIZING_EQUITY.clear()


def _persisted_off(session_date: str) -> bool:
    try:
        from al_sangmoo.infrastructure.persistence import has_leverage_deleverage
        return has_leverage_deleverage(session_date)
    except Exception as exc:
        logger.warning(f"[Leverage] could not read persisted off-session: {exc}")
        return False


def _persist_leverage(session_date: str, mode: bool, reason: str) -> None:
    try:
        from al_sangmoo.infrastructure.persistence import record_leverage_deleverage, save_leverage_mode
        if not mode:
            record_leverage_deleverage(session_date, reason=reason)
        save_leverage_mode(mode)
    except Exception as exc:
        logger.error(f"[Leverage] could not persist leverage state: {exc}")


def resolve_session_leverage_mode(
    spy_close: Optional[float],
    spy_sma200: Optional[float],
    vix: Optional[float],
    session_date: str,
    vix_source: str = "open",
) -> bool:
    """Once-per-session overlay decision (SPY trend from the prior close, VIX per vix_source)."""
    with _LEVERAGE_LOCK:
        if _LEVERAGE_STATE["session"] == session_date:
            return bool(_LEVERAGE_STATE["session_mode"])
        if _persisted_off(session_date):
            _LEVERAGE_STATE.update(session=session_date, session_mode=False, mode=False)
            return False
        overlay = resolve_leverage_overlay(spy_close, spy_sma200, vix)
        if overlay["spy_above_sma200"] is None or overlay["vix_below_20"] is None:
            if _LEVERAGE_STATE["mode"] is None:
                try:
                    from al_sangmoo.infrastructure.persistence import load_leverage_mode
                    _LEVERAGE_STATE["mode"] = load_leverage_mode()
                except Exception:
                    pass
            return bool(_LEVERAGE_STATE["mode"])
        mode = bool(overlay["leverage_mode"])
        _persist_leverage(
            session_date,
            mode,
            reason=f"{vix_source} VIX={overlay.get('vix')} SPY_ABOVE_SMA200={overlay.get('spy_above_sma200')}",
        )
        _LEVERAGE_STATE.update(session=session_date, session_mode=mode, mode=mode)
        return mode


def _vix_close_on_or_before(ref_day: str) -> Optional[float]:
    if ref_day in _VIX_CLOSE_CACHE:
        return _VIX_CLOSE_CACHE[ref_day]
    try:
        import yfinance as yf
        hist = yf.Ticker("^VIX").history(period="1mo")
        closes = [
            (idx.strftime("%Y-%m-%d"), float(v))
            for idx, v in hist["Close"].items()
            if idx.strftime("%Y-%m-%d") <= ref_day and v == v and float(v) > 0
        ] if hist is not None and not hist.empty else []
        val = closes[-1][1] if closes else None
    except Exception:
        val = None
    if val is not None:
        _VIX_CLOSE_CACHE[ref_day] = val
    return val


def _vix_open_on(session_date: str) -> Optional[float]:
    """VIX opening print for session_date (first 1-minute bar of that day), if it exists yet."""
    if session_date in _VIX_OPEN_CACHE:
        return _VIX_OPEN_CACHE[session_date]
    try:
        import yfinance as yf
        hist = yf.Ticker("^VIX").history(period="5d", interval="1m")
        if hist is None or hist.empty:
            return None
        idx = hist.index.tz_convert("America/New_York") if hist.index.tz is not None else hist.index
        day = hist[[d.strftime("%Y-%m-%d") == session_date for d in idx]]
        if day.empty:
            return None
        first = day.iloc[0]
        val = float(first.get("Open") or 0.0)
        if not val > 0:
            val = float(first.get("Close") or 0.0)
        if not val > 0:
            return None
    except Exception:
        return None
    _VIX_OPEN_CACHE[session_date] = val
    return val


def prior_close_leverage_inputs(
    session_date: str, include_vix: bool = True
) -> Tuple[Optional[float], Optional[float], Optional[float], str]:
    """(SPY close, SPY SMA200, VIX close, reference day) for the trading day before session_date."""
    from datetime import date as _date
    from al_sangmoo.core.market_time import previous_us_trading_day
    from al_sangmoo.domain.quant.macro import fetch_spy_trend_regime
    ref_day = previous_us_trading_day(_date.fromisoformat(session_date)).isoformat()
    try:
        history = (fetch_spy_trend_regime() or {}).get("spy_history") or []
    except Exception:
        history = []
    rows = [r for r in history if str(r.get("date")) <= ref_day and r.get("close") and r.get("sma200")]
    spy_close, spy_sma200 = (rows[-1]["close"], rows[-1]["sma200"]) if rows else (None, None)
    return spy_close, spy_sma200, (_vix_close_on_or_before(ref_day) if include_vix else None), ref_day


def current_leverage_mode(now: Optional[Any] = None) -> bool:
    """Shared Guardian/Autopilot leverage decision for the current US session."""
    from al_sangmoo.core.market_time import now_us_eastern, us_equity_session_date
    session = us_equity_session_date(now)
    with _LEVERAGE_LOCK:
        if _LEVERAGE_STATE["session"] == session:
            return bool(_LEVERAGE_STATE["session_mode"])
    spy_close, spy_sma200, _, ref_day = prior_close_leverage_inputs(session, include_vix=False)
    vix, source = _vix_open_on(session), "open"
    if vix is None:
        now_ny = now_us_eastern(now)
        if now_ny.strftime("%Y-%m-%d") != session or (now_ny.hour, now_ny.minute) >= VIX_OPEN_FALLBACK_ET:
            vix, source = _vix_close_on_or_before(ref_day), "prior-close (no open print)"
    return resolve_session_leverage_mode(spy_close, spy_sma200, vix, session, vix_source=source)


# --- Session sizing equity ---------------------------------------------------------------
# KIS paper keeps a filled buy's cost inside sll_ruse_psbl_amt for a while, so cash (and
# equity = holdings + cash) reads high right after a proxy buy. Sizing from that inflated
# equity chained QLD top-ups on 2026-11-05 (25 -> 37 -> 43 -> 47 shares against a target
# of ~26). Proxy targets are therefore sized from the equity seen at the session's first
# plan; satellite moves still change the idle sleeve, since idle = equity - satellites.
def session_sizing_equity(equity_usd: float, now: Optional[Any] = None) -> float:
    """Equity anchored at the first cash-proxy plan of the current US session (persisted)."""
    from al_sangmoo.core.market_time import us_equity_session_date
    equity = float(equity_usd or 0.0)
    if equity <= 0:
        return equity
    session = us_equity_session_date(now)
    with _LEVERAGE_LOCK:
        if session in _SIZING_EQUITY:
            return _SIZING_EQUITY[session]
        try:
            from al_sangmoo.infrastructure.persistence import record_proxy_sizing_equity
            anchored = record_proxy_sizing_equity(session, equity)
        except Exception as exc:
            logger.error(f"[CashProxy] could not persist sizing equity: {exc}")
            anchored = equity
        _SIZING_EQUITY.clear()
        _SIZING_EQUITY[session] = anchored
        return anchored


class CashProxySleeve:
    """
    Stateful guard tracking the last proxy buy per ticker. Enforces the sell
    cooldown and single-authority ownership between Guardian and Autopilot.
    """

    def __init__(
        self,
        cooldown_sec: float = PROXY_SELL_COOLDOWN_SEC,
        authority_ttl_sec: float = 1800.0,
    ):
        self._cooldown_sec = float(cooldown_sec)
        self._authority_ttl_sec = float(authority_ttl_sec)
        self._last_buy_ts: Dict[str, float] = {}
        self._authority_owner: Optional[str] = None
        self._authority_acquired_at: float = 0.0
        self._lock = threading.Lock()

    def record_buy(self, ticker: str, ts: Optional[float] = None) -> None:
        """Record a proxy buy so the sell cooldown starts ticking."""
        sym = str(ticker or "").upper().strip()
        if not sym:
            return
        stamp = float(ts if ts is not None else time.time())
        with self._lock:
            self._last_buy_ts[sym] = stamp

    def seconds_until_free(self, ticker: str, now: Optional[float] = None) -> float:
        """Seconds remaining before ``ticker`` may be sold (0.0 if already free)."""
        sym = str(ticker or "").upper().strip()
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            last = self._last_buy_ts.get(sym)
        if last is None:
            return 0.0
        remaining = self._cooldown_sec - (now_ts - last)
        return remaining if remaining > 0.0 else 0.0

    def can_free_proxy(self, ticker: str, now: Optional[float] = None) -> bool:
        """True when the proxy sell cooldown has elapsed for ``ticker``."""
        return self.seconds_until_free(ticker, now=now) <= 0.0

    def free_proxy_cash_for_entry(
        self,
        ticker: str,
        needed_usd: float,
        current_qty: float,
        price: float,
        satellite_search_done: bool,
        now: Optional[float] = None,
    ) -> Dict[str, object]:
        """
        SSOT for ``_free_proxy_cash_for_entry``: decide whether to liquidate part
        of the proxy to fund a satellite entry.
        """
        sym = str(ticker or "").upper().strip()
        px = float(price or 0.0)
        held = float(current_qty or 0.0)
        need = float(needed_usd or 0.0)

        if not satellite_search_done:
            return {"action": "HOLD", "qty": 0, "reason": "SATELLITE_SEARCH_PENDING"}
        if px <= 0 or held <= 0:
            return {"action": "HOLD", "qty": 0, "reason": "NO_PROXY_INVENTORY"}
        if need <= 0:
            return {"action": "HOLD", "qty": 0, "reason": "NO_CASH_NEEDED"}

        remaining = self.seconds_until_free(sym, now=now)
        if remaining > 0.0:
            return {
                "action": "HOLD",
                "qty": 0,
                "reason": "PROXY_SELL_COOLDOWN",
                "cooldown_remaining_sec": round(remaining, 1),
            }

        qty_needed = int(-(-need // px))  # ceil(need / px)
        qty = min(int(held), max(0, qty_needed))
        if qty <= 0:
            return {"action": "HOLD", "qty": 0, "reason": "NEGLIGIBLE_AMOUNT"}

        return {"action": "SELL", "qty": qty, "reason": "FUND_SATELLITE_ENTRY"}

    def _expire_stale_authority_unlocked(self, now_ts: float) -> None:
        if (
            self._authority_owner is not None
            and self._authority_acquired_at > 0.0
            and self._authority_ttl_sec > 0.0
            and (now_ts - self._authority_acquired_at) >= self._authority_ttl_sec
        ):
            self._authority_owner = None
            self._authority_acquired_at = 0.0

    def acquire_authority(self, owner: str, now: Optional[float] = None) -> bool:
        """Claim exclusive proxy-order authority for ``owner``."""
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            self._expire_stale_authority_unlocked(now_ts)
            if self._authority_owner in (None, owner):
                self._authority_owner = owner
                self._authority_acquired_at = now_ts
                return True
            return False

    def release_authority(self, owner: str) -> None:
        """Release authority if ``owner`` currently holds it."""
        with self._lock:
            if self._authority_owner == owner:
                self._authority_owner = None
                self._authority_acquired_at = 0.0

    def authority_owner(self, now: Optional[float] = None) -> Optional[str]:
        now_ts = float(now if now is not None else time.time())
        with self._lock:
            self._expire_stale_authority_unlocked(now_ts)
            return self._authority_owner

    def reset(self) -> None:
        """Clear all state (test isolation)."""
        with self._lock:
            self._last_buy_ts.clear()
            self._authority_owner = None
            self._authority_acquired_at = 0.0


default_cash_proxy_sleeve = CashProxySleeve()


def satellite_entry_blocker(now: Optional[float] = None) -> Optional[str]:
    """
    Why a satellite entry is in progress, or None:
      - "AUTOPILOT_AUTHORITY": Autopilot holds the sleeve while freeing proxy cash,
      - "PROXY_FREE_CASH_SELL": a proxy sell for the entry awaits reconciliation,
      - "SATELLITE_BUY_PENDING": a submitted satellite BUY awaits fill/reconciliation.
    """
    if default_cash_proxy_sleeve.authority_owner(now=now) == "AUTOPILOT_ENTRY":
        return "AUTOPILOT_AUTHORITY"
    try:
        from al_sangmoo.infrastructure.persistence import (
            get_proxy_order_intents,
            get_satellite_order_intents,
        )

        for intent in get_proxy_order_intents():
            if (
                str(intent.get("side") or "").upper() == "SELL"
                and str(intent.get("owner") or "").upper() == "AUTOPILOT_FREE_CASH"
            ):
                return "PROXY_FREE_CASH_SELL"
        for intent in get_satellite_order_intents():
            if str(intent.get("side") or "").upper() == "BUY":
                return "SATELLITE_BUY_PENDING"
    except Exception:
        pass
    return None


def is_satellite_entry_in_progress(now: Optional[float] = None) -> bool:
    """
    True when Autopilot is actively freeing proxy cash for a satellite entry,
    waiting for a reconciled proxy-sell to convert into a satellite buy, or
    waiting for a submitted satellite BUY order to fill and reconcile.

    While this returns True, neither Guardian nor Autopilot may re-park cash
    back into the QQQ/QLD proxy sleeve.
    """
    return satellite_entry_blocker(now=now) is not None

