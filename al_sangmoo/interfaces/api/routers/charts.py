import os
import json
import re
import time
import asyncio
import logging
from datetime import datetime
from fastapi import APIRouter, HTTPException
from al_sangmoo.core.constants import is_market_ticker
from al_sangmoo.core.market_time import previous_trading_day_for_ticker, session_date_for_ticker
from al_sangmoo.domain.quant.ticker_resolver import resolve_ticker
from generate_dashboard_feed import compute_all_indicators, atomic_save_json

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Charts"])

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
CHARTS_DIR = os.path.join(BASE_DIR, "data", "charts")
MIN_DAILY_BARS = 250

CHART_CACHE = {}
CACHE_TTL_SECONDS = 3.0
CHART_CACHE_MAX_ENTRIES = 150

TICKER_QUERY_PATTERN = re.compile(r'^[A-Za-z0-9가-힣.\^=-]{1,15}$')
NON_SYMBOL_CHARS = re.compile(r'[^A-Za-z0-9.\^=-]')
INVALID_TICKER_DETAIL = "유효하지 않은 종목 티커입니다."

# Indicator lines carried flat to the live session bar (forward cloud spans are left alone).
SESSION_LINE_KEYS = ("kijun_line", "tenkan_line", "sma20", "sma60")
UP_BAR_COLOR = "#059669"
DOWN_BAR_COLOR = "#dc2626"
FALLBACK_SESSION_VOLUME = 1000000.0


def _daily_bar_count(data) -> int:
    if not isinstance(data, dict):
        return 0
    candles = data.get("candles")
    if isinstance(candles, list) and candles:
        return len(candles)
    tf = data.get("timeframes")
    daily = tf.get("daily") if isinstance(tf, dict) else None
    dc = daily.get("candles") if isinstance(daily, dict) else None
    return len(dc) if isinstance(dc, list) else 0


def _harmonize_live_price(live: float, ref: float | None) -> float | None:
    """
    Drop or rescale a live quote that would turn the last daily bar into a
    fake 장대양봉 (KIS integer ticks, KRW, allocation amounts, volume).
    """
    try:
        live = float(live)
    except (TypeError, ValueError):
        return None
    if live <= 0:
        return None
    try:
        ref = float(ref or 0)
    except (TypeError, ValueError):
        ref = 0.0
    if ref <= 0:
        return round(live, 2)
    ratio = live / ref
    if 0.85 <= ratio <= 1.15:
        return round(live, 2)
    if ratio > 1.15:
        for div in (10, 100, 1000, 10000):
            cand = live / div
            if cand > 0 and 0.85 <= (cand / ref) <= 1.15:
                return round(cand, 2)
    return None


def get_market_session_date(ticker_sym: str) -> str:
    """
    Determines active financial trading session date (Trade Date):
    - US stocks (NYSE/NASDAQ): New session begins at 09:30 America/New_York (DST-aware).
      Before 09:30 ET (overnight, pre-market), the active trade date is the previous completed session.
      After 09:30 ET, the active trade date is today.
      Prevents after-market quotes from prematurely creating tomorrow's empty candle bar!
    - Korean stocks (.KS/.KQ): Rolls over at 09:00 KST.
    """
    return session_date_for_ticker(ticker_sym)


# ------------------------------------------------------------------ real-time enrichment

def _through_session(points: list, session_date: str) -> list:
    """Points dated up to the active session; anything later was written ahead of the session roll."""
    return [p for p in points if str(p.get("time", "")) <= session_date]


def _fetch_realtime_candle(ticker: str) -> dict:
    """Today's O/H/L/C/V from the broker, or {} when it has none."""
    from al_sangmoo.infrastructure.brokers.kis_broker import default_kis_broker
    try:
        candle = default_kis_broker.get_realtime_candle(ticker)
    except Exception as e:
        logger.debug("Failed to get realtime candle for %s: %s", ticker, e)
        return {}
    return candle if candle and isinstance(candle, dict) else {}


def _held_position_price(ticker: str):
    """Current price of the ticker in the live ledger (SQLite SSOT), when it is held."""
    try:
        from al_sangmoo.infrastructure.persistence import get_live_portfolio
        for h in get_live_portfolio().get("holdings", []):
            if isinstance(h, dict) and h.get("ticker", "").upper() == ticker:
                val = float(h.get("current_price", 0))
                if val > 0:
                    return val
    except Exception as e:
        logger.debug("Failed to query live portfolio price for chart %s: %s", ticker, e)
    return None


def _session_candle(session_date: str, quote: dict, live_price: float, prev_close: float) -> dict:
    """The active session's bar. Missing O/H/L (e.g. the price came from the ledger) fall back to the previous close."""
    open_price = quote.get("open")
    high_price = quote.get("high")
    low_price = quote.get("low")
    if open_price is None or open_price <= 0:
        open_price = prev_close
    if high_price is None or high_price <= 0:
        high_price = max(open_price, live_price)
    else:
        high_price = max(high_price, open_price, live_price)
    if low_price is None or low_price <= 0:
        low_price = min(open_price, live_price)
    else:
        low_price = min(low_price, open_price, live_price)
    return {
        "time": session_date,
        "open": round(float(open_price), 2),
        "high": round(float(high_price), 2),
        "low": round(float(low_price), 2),
        "close": live_price,
    }


def _sync_session_candle(holder: dict, session_date: str, candle: dict) -> None:
    """Prune holder["candles"] to the session and update (or append) the session bar."""
    holder["candles"] = _through_session(holder["candles"], session_date)
    if holder["candles"]:
        last_c = dict(holder["candles"][-1])
        last_date = str(last_c.get("time", ""))
        if last_date == session_date:
            last_c.update(candle)
            holder["candles"][-1] = last_c
        elif last_date < session_date:
            holder["candles"].append(candle)


def _sync_session_volume(holder: dict, session_date: str, volume_val, is_up: bool) -> None:
    """Prune holder["volume"] to the session and write the session bar's volume."""
    holder["volume"] = _through_session(holder["volume"], session_date)
    if holder["volume"] and len(holder.get("candles", [])) > 0:
        last_v = dict(holder["volume"][-1])
        last_v_date = str(last_v.get("time", ""))
        v_val = float(volume_val) if (volume_val is not None and volume_val > 0) else float(last_v.get("value", FALLBACK_SESSION_VOLUME))
        vol_payload = {
            "time": session_date,
            "value": v_val,
            "color": UP_BAR_COLOR if is_up else DOWN_BAR_COLOR,
        }
        if last_v_date == session_date:
            holder["volume"][-1] = vol_payload
        elif last_v_date < session_date:
            holder["volume"].append(vol_payload)


def _extend_indicator_lines(data: dict, session_date: str) -> None:
    for line_key in SESSION_LINE_KEYS:
        if line_key in data and isinstance(data[line_key], list) and len(data[line_key]) > 0:
            data[line_key] = _through_session(data[line_key], session_date)
            if data[line_key]:
                last_pt = dict(data[line_key][-1])
                if str(last_pt.get("time", "")) < session_date:
                    data[line_key].append({
                        "time": session_date,
                        "value": last_pt.get("value", 0)
                    })


def _sync_timeframes(data: dict, session_date: str, candle: dict, volume_val, is_up: bool) -> None:
    """Daily timeframe mirrors the top-level series; weekly / monthly fold the live price into their open bar."""
    if not ("timeframes" in data and isinstance(data["timeframes"], dict)):
        return
    live_price = candle["close"]
    for tf_key, tf_data in data["timeframes"].items():
        if not isinstance(tf_data, dict):
            continue
        if "candles" in tf_data and len(tf_data["candles"]) > 0:
            if tf_key == "daily":
                _sync_session_candle(tf_data, session_date, candle)
            else:
                last_tf = dict(tf_data["candles"][-1])
                last_tf["close"] = live_price
                last_tf["high"] = max(float(last_tf.get("high", live_price)), live_price)
                last_tf["low"] = min(float(last_tf.get("low", live_price)), live_price)
                tf_data["candles"][-1] = last_tf

        if tf_key == "daily" and "volume" in tf_data and isinstance(tf_data["volume"], list) and len(tf_data["volume"]) > 0:
            _sync_session_volume(tf_data, session_date, volume_val, is_up)


def _update_kijun_gap(data: dict, live_price: float) -> None:
    """Kijun gap and its narrative, re-stated against the live price."""
    kijun_val = float(data.get("kijun", 0))
    if kijun_val > 0:
        gap = round(((live_price - kijun_val) / kijun_val) * 100, 2)
        data["kijun_gap_pct"] = gap
        if "intelligence" in data and isinstance(data["intelligence"], dict):
            kijun_info = data["intelligence"].get("kijun")
            if isinstance(kijun_info, dict):
                sign = "+" if gap >= 0 else ""
                kijun_info["desc"] = f"현재가 ${live_price:.2f} / 26일선 ${kijun_val:.2f} (이격 {sign}{gap:.1f}%)"
                kijun_info["val"] = f"${kijun_val:.2f} ({sign}{gap:.1f}%)"


def _enrich_chart_with_realtime_price(data: dict, ticker: str) -> dict:
    """
    Enriches modular chart data with official real-time price from KIS OpenAPI / yfinance.
    Updates latest_close, active session candle (matching market trading session date), volume, and indicators.
    """
    if not isinstance(data, dict):
        return data

    session_date = get_market_session_date(ticker)

    # 1. Real-time daily candle from the broker; 2. else the held position's price from the ledger.
    quote = _fetch_realtime_candle(ticker)
    live_price = quote.get("close")
    volume_val = quote.get("volume")
    if live_price is None or live_price <= 0:
        held_price = _held_position_price(ticker)
        if held_price is not None:
            live_price = held_price

    # 3. If still no live price, do NOT synthesize a fake 0-height candle.
    if live_price is None or live_price <= 0:
        if "candles" in data and isinstance(data["candles"], list):
            data["candles"] = _through_session(data["candles"], session_date)
        return data

    ref_close = None
    if isinstance(data.get("candles"), list) and data["candles"]:
        try:
            ref_close = float(data["candles"][-1].get("close") or 0)
        except (TypeError, ValueError):
            ref_close = None
    live_price = _harmonize_live_price(live_price, ref_close)

    if not live_price or live_price <= 0:
        return data

    live_price = round(float(live_price), 2)
    data["latest_close"] = live_price

    candle = _session_candle(session_date, quote, live_price, prev_close=ref_close or live_price)
    is_up = live_price >= candle["open"]

    if "candles" in data and isinstance(data["candles"], list) and len(data["candles"]) > 0:
        _sync_session_candle(data, session_date, candle)
    if "volume" in data and isinstance(data["volume"], list) and len(data["volume"]) > 0:
        _sync_session_volume(data, session_date, volume_val, is_up)
    _extend_indicator_lines(data, session_date)
    _sync_timeframes(data, session_date, candle, volume_val, is_up)
    _update_kijun_gap(data, live_price)

    return data


# ------------------------------------------------------------------------ chart lookup

def _validated_query(ticker: str) -> str:
    raw_query = ticker.strip()
    if not raw_query or len(raw_query) > 15 or ".." in raw_query or "/" in raw_query or "\\" in raw_query:
        raise HTTPException(status_code=400, detail=INVALID_TICKER_DETAIL)
    if not TICKER_QUERY_PATTERN.match(raw_query):
        raise HTTPException(status_code=400, detail=INVALID_TICKER_DETAIL)
    return raw_query


def _clean_symbol(text: str) -> str:
    return NON_SYMBOL_CHARS.sub('', text).strip().upper()


def _chart_path(symbol: str) -> str:
    return os.path.abspath(os.path.join(CHARTS_DIR, f"{symbol}.json"))


def _inside_charts_dir(path: str) -> bool:
    return path.startswith(os.path.abspath(CHARTS_DIR) + os.sep)


def _resolve_chart_symbols(raw_query: str) -> tuple:
    """(cleaned symbol, resolved symbol). An exact symbol whose chart file is on disk skips name resolution."""
    raw_clean = _clean_symbol(raw_query)
    direct_file = _chart_path(raw_clean)
    if os.path.exists(direct_file) and _inside_charts_dir(direct_file) and is_market_ticker(raw_clean):
        return raw_clean, raw_clean
    ticker_resolved = resolve_ticker(raw_query)
    return _clean_symbol(ticker_resolved), ticker_resolved


def _memory_cached(ticker_clean: str, ticker_resolved: str, now: float):
    """A cached payload younger than the TTL; rejected when it belongs to a different ticker."""
    for cache_key in (ticker_clean, ticker_resolved):
        if cache_key in CHART_CACHE:
            entry = CHART_CACHE[cache_key]
            if isinstance(entry, dict) and "data" in entry and (now - entry.get("timestamp", 0) < CACHE_TTL_SECONDS):
                cached = entry["data"]
                cached_tk = str((cached or {}).get("ticker", "")).upper()
                if cached and (not cached_tk or cached_tk == ticker_clean):
                    return cached
    return None


def _misses_completed_session(candles: list, ticker_clean: str) -> bool:
    """
    True when the cached series stops before the last completed session.
    If the active session is 2026-08-27, the last candle should be at least 2026-08-26;
    2026-08-25 or older means a completed day is missing and the chart must be recomputed.
    """
    last_c_date = str(candles[-1].get("time", ""))
    session_date = get_market_session_date(ticker_clean)
    try:
        s_dt = datetime.strptime(session_date, "%Y-%m-%d").date()
        prev_session_str = previous_trading_day_for_ticker(ticker_clean, s_dt).strftime("%Y-%m-%d")
        return last_c_date < prev_session_str
    except Exception:
        return False


def _read_chart_file(chart_file: str, ticker_clean: str):
    """The per-ticker JSON file, or None when it is absent, unreadable, another ticker's or too short."""
    if not os.path.exists(chart_file):
        return None
    try:
        with open(chart_file, "r", encoding="utf-8") as f:
            cached_data = json.load(f)
        if not (cached_data and cached_data.get("ticker", "").upper() == ticker_clean):
            return None
        if _daily_bar_count(cached_data) < MIN_DAILY_BARS:
            return None
        return cached_data
    except Exception:
        return None


def _load_cached_chart(chart_file: str, ticker_clean: str):
    """The per-ticker file when it is also current: None once it is behind by a completed session."""
    cached_data = _read_chart_file(chart_file, ticker_clean)
    if cached_data is None:
        return None
    try:
        candles = cached_data.get("candles", [])
        if candles and _misses_completed_session(candles, ticker_clean):
            return None
    except Exception:
        return None
    return cached_data


def _load_alias_chart(ticker_resolved: str, ticker_clean: str):
    """The file stored under the resolved symbol, when resolution and cleaning disagree on the name."""
    alt_file = _chart_path(ticker_resolved)
    if not (os.path.exists(alt_file) and _inside_charts_dir(alt_file)):
        return None
    try:
        with open(alt_file, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        loaded_tk = str((loaded or {}).get("ticker", "")).upper()
        if loaded and (not loaded_tk or loaded_tk in (ticker_clean, str(ticker_resolved).upper())):
            return None if _daily_bar_count(loaded) < MIN_DAILY_BARS else loaded
        return None
    except Exception:
        return None


def _compute_from_broker_history(sym: str):
    """Indicators computed from KIS daily bars, for symbols Yahoo cannot serve."""
    try:
        from al_sangmoo.infrastructure.brokers.kis_broker import default_kis_broker
        ohlcv = default_kis_broker.get_daily_ohlcv(sym)
        if ohlcv is None:
            return None
        return compute_all_indicators(sym, df=ohlcv)
    except Exception as e:
        logger.exception("KIS chart fallback failed for %s: %s", sym, e)
        return None


async def _compute_chart(ticker_clean: str, ticker_resolved: str):
    """On-demand compute for symbols without a usable file: Yahoo history first, then KIS history."""
    symbols = [ticker_clean] if ticker_resolved == ticker_clean else [ticker_clean, ticker_resolved]
    for compute in (compute_all_indicators, _compute_from_broker_history):
        for sym in symbols:
            data = await asyncio.to_thread(compute, sym)
            if data:
                return data
    return None


def _save_or_keep_previous(chart_file: str, data: dict, ticker_clean: str) -> dict:
    """Persist a fresh compute, unless it is shorter than a healthy file already on disk: then serve that file."""
    new_n = _daily_bar_count(data)
    old_n = 0
    old_payload = None
    if os.path.exists(chart_file):
        try:
            with open(chart_file, "r", encoding="utf-8") as f:
                old_payload = json.load(f)
            old_n = _daily_bar_count(old_payload)
        except Exception:
            old_payload = None
    if new_n >= MIN_DAILY_BARS and new_n >= old_n:
        try:
            atomic_save_json(chart_file, data)
        except Exception as e:
            logger.exception("Failed to atomic_save_json chart for %s: %s", ticker_clean, e)
    elif old_n >= MIN_DAILY_BARS and new_n < old_n and old_payload:
        return old_payload
    return data


def _remember(ticker_clean: str, ticker_resolved: str, data: dict, now: float) -> None:
    # Bounded cache: past the cap, the oldest-inserted entry goes.
    if len(CHART_CACHE) > CHART_CACHE_MAX_ENTRIES:
        first_key = next(iter(CHART_CACHE))
        del CHART_CACHE[first_key]

    CHART_CACHE[ticker_clean] = {"data": data, "timestamp": now}
    if ticker_resolved != ticker_clean:
        CHART_CACHE[ticker_resolved] = {"data": data, "timestamp": now}


@router.get("/api/chart/{ticker}")
@router.get("/api/charts/{ticker}")
async def get_chart_data(ticker: str):
    """
    Returns high-performance modular chart data for a specific ticker.
    1. In-memory fast cache with 3s TTL
    2. Individual JSON file cache (data/charts/{ticker}.json)
    3. On-demand async compute fallback (via asyncio.to_thread)
    4. Real-time price enrichment from KIS OpenAPI
    """
    raw_query = _validated_query(ticker)
    ticker_clean, ticker_resolved = _resolve_chart_symbols(raw_query)
    if not ticker_clean:
        raise HTTPException(status_code=400, detail=INVALID_TICKER_DETAIL)
    if not is_market_ticker(ticker_clean):
        raise HTTPException(status_code=404, detail=f"'{ticker}' 종목의 시세 데이터를 불러올 수 없습니다.")

    now = time.time()
    cached = _memory_cached(ticker_clean, ticker_resolved, now)
    if cached:
        return cached

    chart_file = _chart_path(ticker_clean)
    charts_dir_abs = os.path.abspath(CHARTS_DIR)

    # Path traversal protection
    if not chart_file.startswith(charts_dir_abs + os.sep) and chart_file != charts_dir_abs:
        raise HTTPException(status_code=400, detail="유효하지 않은 차트 파일 경로입니다.")

    data = _load_cached_chart(chart_file, ticker_clean)
    if not data and ticker_resolved != ticker_clean:
        data = _load_alias_chart(ticker_resolved, ticker_clean)
    if not data:
        # Newly searched stocks not in the pre-computed files.
        data = await _compute_chart(ticker_clean, ticker_resolved)
        if data:
            data = _save_or_keep_previous(chart_file, data, ticker_clean)
        else:
            # Both data sources failed. A stored chart that is a session behind is still better
            # than an error page; it stays stale on disk, so the next request recomputes again.
            data = _read_chart_file(chart_file, ticker_clean)
            if data:
                logger.warning("Chart recompute returned no data for %s; serving the stored file", ticker_clean)

    if not data:
        raise HTTPException(status_code=404, detail=f"'{ticker}' ({ticker_resolved}) 종목의 시세 데이터를 불러올 수 없습니다.")

    # Official real-time price from KIS OpenAPI (off the event loop)
    try:
        data = await asyncio.to_thread(_enrich_chart_with_realtime_price, data, ticker_clean)
    except Exception as e:
        logger.exception("Failed to enrich chart with realtime price for %s: %s", ticker_clean, e)

    _remember(ticker_clean, ticker_resolved, data, now)
    return data
